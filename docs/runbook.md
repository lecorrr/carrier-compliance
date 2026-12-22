# Runbook

Each alarm links to its page here. Commands expect this first:

```bash
export AWS_REGION=eu-central-1
NAME=carrier-compliance-prod
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
```

Logs are JSON, one log group per function: `/aws/lambda/carrier-compliance-prod-<function>`. The
queries below are for CloudWatch Logs Insights.

## The API answers with errors

At least five answers in five minutes were a 5xx.

1. Which kind is it? In the log group of `api`:

   ```
   filter level = "ERROR" | stats count(*) as errors by message, exception_name | sort errors desc
   ```

2. `a dependency is down` means clients got a 503, usually because of the database.
   - Is the Neon project suspended because its monthly hours are used up? Upgrade it, or wait for the
     next month.
   - Is Neon itself down? Check its status page. Nothing has to be restarted afterwards.
3. `request failed` is a 500 and a bug of ours. If it began with a release,
   [go back](#going-back-to-the-previous-version) first and look for the cause afterwards.

## The API is slow

One request in twenty took over three seconds, for fifteen minutes.

1. In the log group of `api`:

   ```
   filter message = "request" | stats count(*) as requests, pct(duration_ms, 95) as p95 by route
   | sort requests desc
   ```

2. Only a few requests, spread over all routes: the first request after a quiet time starts a
   function and wakes the database. Nothing is broken. If it matters, keep the database awake with a
   paid plan.
3. One route: its query. Statements are cut off after ten seconds and then show up as errors.

## Messages in a dead-letter queue

A message failed at every attempt, and nothing tries it again. What has not happened:

| Queue | Consequence |
|---|---|
| `checks` | The carriers in the message were not checked: one, if only its own rows are odd, or up to 50. The next daily run tries them again |
| `certificates` | An uploaded certificate was not read |
| `announcements` | One change was announced to nobody |
| `orders` | One change did not reach one webhook |

1. Read the messages. They stay in the queue.

   ```bash
   aws sqs receive-message --visibility-timeout 0 --max-number-of-messages 10 --query 'Messages[].Body' \
     --queue-url "https://sqs.$AWS_REGION.amazonaws.com/$ACCOUNT/$NAME-checks-dead-letters"
   ```

2. Read why. In the log group of the function that reads the queue (`check`, `certificate`,
   `announce` or `deliver`):

   ```
   filter message = "message failed" | sort @timestamp desc | limit 20
   | display @timestamp, message_id, attempt, exception
   ```

   - `FederalFormatError`: the federal portal changed something, for everybody or in the rows of the
     carrier it names. `make contract` counts the rows that do not fit. Correct
     `src/carrier_compliance/federal/` and release.
   - `ConfigError`: the message names the setting.
   - `ValidationError`: the message itself is broken.
3. When the cause is gone, send them back. Repeating any of this work is safe.

   ```bash
   aws sqs start-message-move-task \
     --source-arn "arn:aws:sqs:$AWS_REGION:$ACCOUNT:$NAME-checks-dead-letters"
   ```

4. Drop them only if the messages themselves are broken.

   ```bash
   aws sqs purge-queue --queue-url "https://sqs.$AWS_REGION.amazonaws.com/$ACCOUNT/$NAME-checks-dead-letters"
   ```

## Checks are late

A check has waited for an hour, or a carrier was not checked for 26 hours. Brokers may be looking at
an old answer.

1. Is the federal portal down? In the log group of `check`:

   ```
   filter message like "put back" | stats count(*) as times by message | sort times desc
   ```

   Then there is nothing to do. The messages try again for about an hour, after that they are
   [dead letters](#messages-in-a-dead-letter-queue) to send back once the portal answers.
2. Did the daily run start? In the log group of `routine`, look for `daily checks queued` at 09:00 New
   York time. If not, start it:

   ```bash
   aws lambda invoke --function-name "$NAME-routine" --cli-binary-format raw-in-base64-out \
     --payload '{"job":"queue_daily_checks"}' /dev/stdout
   ```

## Scheduled jobs fail

One of the jobs (`queue_daily_checks`, `publish_outbox`, `tidy_up`) failed three times. In the log
group of `routine`:

```
filter level = "ERROR" or @message like "Traceback" | sort @timestamp desc | limit 20
```

The usual cause is the database; see [The API answers with errors](#the-api-answers-with-errors).
The next run catches up by itself. Only `queue_daily_checks` runs once a day: start it by hand as
above.

## The API function crashes

It stopped with an error of its own or ran out of time, so the client got an answer from the gateway
and not from us. One crash is enough to ring this alarm.

1. In the log group of `api`:

   ```
   filter @message like /Task timed out|Traceback|errorType/ | sort @timestamp desc | limit 20
   ```

2. If it began with a release, [go back](#going-back-to-the-previous-version) first and look for the
   cause afterwards.
3. Otherwise treat it as [The API answers with errors](#the-api-answers-with-errors).

## A release failed

No alarm for this one: the deploy workflow is red. The API has kept its old version, and
CloudFormation has undone the rest, so there is nothing to repair in a hurry.

1. The log of the deploy job names the resource that failed. If it is `Custom::VersionCheck`, the new
   version did not show that it reaches its database and its table, and the reason is what it answered.
   The log group of `release` has every try.
2. Correct it and release a new version. The migrations of the failed release stay, and the old version
   works with them.
3. If only a secret was wrong, no new version is needed: `make secrets REPLACE=<name>`, then "Re-run all
   jobs" on the same run.

At the very first release there is no old version yet. CloudFormation then removes what it had made.

## Going back to the previous version

Deploy the previous tag. Its migrations leave a newer schema alone, and it works on it.

On GitHub: Actions, deploy, the run of the previous tag, "Re-run all jobs". Or from a laptop:

```bash
git checkout v0.1.0 && make install deploy
```

## Many carriers went to review at once

No alarm for this one; a broker will tell you. The reason they see is `register_entry_missing`.

1. Does its message say that the previous register "could not be read"? In the log group of `check`:

   ```
   filter message = "the previous register is gone" | stats count(*) as times by reason
   ```

   Then the portal no longer offers the dataset that was closed in May 2026. Look for its successor on
   data.transportation.gov and correct `PREVIOUS` in `src/carrier_compliance/federal/client.py`.
   Without one these carriers stay with a person, which is right.
2. Otherwise the current register has lost entries. `make contract` tells if it is most of them.

## Following one request

Every answer carries `x-correlation-id`, and errors repeat it in their body. The same id is in every
log line, queue message, event and webhook that followed from the request. Over all log groups that
start with `/aws/lambda/carrier-compliance-prod`:

```
filter correlation_id = "put the id here" | sort @timestamp | display @timestamp, service, message
```

## Replacing a secret

```bash
make secrets REPLACE=openai_api_key
```

Then release a new version, because a running function keeps what it read when it started. What to
expect until the release is through:

- `jwt_key`: people have to refresh their session, which their client does by itself.
- `database_url`: open connections go on working, new ones are refused, and clients get a 503.
- `sealing_key` cannot be replaced: the stored webhook secrets would be lost.

## Restoring data

- PostgreSQL: Neon can bring the database back to an earlier moment, on the free plan up to six hours
  back. Restore into a new branch first and look at it there.
- DynamoDB: point-in-time recovery is on, for 35 days. It restores into a new table.
- S3: every version of a file is kept; delete the marker to bring a deleted one back.

None of these restores has been practised on AWS yet.
