# Drills

`make drill` breaks the local stack in eight ways and checks what a broker and the person on call
would see. The pipeline runs it on every push. The times below are from a run on 23 December 2026
on the local stack: the real CDK stacks and code on an AWS emulator, with PostgreSQL 18. They are
not from AWS.

| Drill | What a broker sees | What brings it back | Time |
|---|---|---|---|
| The federal portal is down | A new carrier stays `unchecked` | Nothing to do: the check tries again after a minute | 1 min |
| The portal renames a column | The same, and never a wrong "not registered" | A corrected release, then the dead letters sent back | alarm after 6 s, checked 1 s after the replay |
| A broken message in the queue | Nothing: other carriers are checked as usual | Somebody looks at it and drops it | in the dead letters after 6 s |
| S3 announces one upload three times | Nothing: it is read and paid for once | Nothing to do | |
| A customer's webhook answers 503 | One notification comes late, with the same `webhook-id` | Nothing to do: next attempt after 30 s | 31 s |
| PostgreSQL ends all connections and takes no new ones | 503 "try again" | Nothing to restart once it is back | at once |
| The process dies between saving a change and announcing it | The notification comes late | The half-hourly run | |
| A release has a typo in a setting | Nothing: the old version answers every call | Nothing to do: CloudFormation undoes the release | 52 s |

<details>
<summary>Output of the run</summary>

```
federal-outage: The federal data portal is down while a carrier is added.
     0.2 s  portal down, carrier added: the API accepts it as before
     2.7 s  check put back, next attempt in 60 s: message put back: Motus Insur - All With History: HTTP 503
     2.8 s  the carrier reads 'unchecked', nothing was given up
     2.8 s  portal back
    63.1 s  checked without help: review

renamed-column: The portal renames a column. Retrying cannot help, and guessing would be worse.
     0.2 s  column renamed, carrier added
     5.7 s  in the dead-letter queue, where the alarm is: FederalFormatError: usdot_number is missing from a row with [...]
     5.8 s  the carrier reads 'unchecked' and not 'not registered'
     5.8 s  column name fixed, dead letters replayed
     6.8 s  checked: review

poison-message: Something that is not a check request lands in the queue.
     0.3 s  a broken message sent, then a carrier added
     2.9 s  the carrier is checked as usual: review
     6.4 s  the broken one is in the dead-letter queue after attempts [1, 2, 3, 4, 5]
     6.4 s  looked at and dropped

repeated-upload-event: S3 announces the same upload three times. A reading costs money, so it happens once.
     1.3 s  certificate uploaded, read and accepted
     4.3 s  the same event twice more: both skipped, 'already read'
     4.4 s  the certificate is unchanged

receiver-down: A customer's webhook endpoint answers 503 for a while.
     0.7 s  first attempt answered with 503
    30.6 s  second attempt accepted
    30.6 s  both carried the same webhook-id, so the receiver can tell a repeat
    30.6 s  delivery log: delivered, 2 attempts

database-down: PostgreSQL ends every connection and accepts no new one.
     0.2 s  database closed: ready answers 503, {'database': 'failing', 'table': 'ok'}
     0.2 s  the API answers 503 'try_again' and not an error of its own
     0.8 s  a check fails and goes back to its queue
     0.8 s  database open: the API works again at once, nothing was restarted

crash-after-commit: The process dies after saving a change and before announcing it.
     0.2 s  a saved event that nobody announced
     2.6 s  the half-hourly job, started by hand here, publishes it
     2.6 s  it reached the webhook, once

broken-release: A release with a typo in a setting goes out while a client keeps calling.
    51.6 s  released, refused and undone
    51.6 s  the new version was asked and said: it stopped with ConfigError: CC_FEDERAL_BASE_URL: Value error, expected http://host or https://host
    51.6 s  the client called 206 times and always got an answer
    54.8 s  version 1 still answers, checks work: review
```

</details>

Two more were tried by hand. Going back a version: an invented one with one more migration was released,
then 0.1.0 again. That took 24 seconds, the newer schema stayed, and `make smoke` passed. And a release
while the database takes no connections: it was refused, and undone while the database was still closed.

## What went wrong on the way, and what changed

**The first deployment would have stopped halfway.** *Seen in other people's reports, while finding out
whether an account on AWS's Free plan is enough.* AWS lists CodeDeploy as included there and refuses it
all the same, and every release went through CodeDeploy. Now CloudFormation asks the new version itself,
and `make preflight` asks the account about every service before anything is created. Then `docs/aws.md`
was followed word by word, with the real AWS CLI and an empty emulator as the account. That showed three
more:

- The scripts could not use `aws login`, the sign-in without a stored key. boto3 needs an extra package
  for it.
- They did not see the region that the page told to set. boto3 does not read `AWS_REGION`.
- A first release that fails would have kept a log group, and the next attempt would have stopped at
  "already exists". The emulator forgives that, AWS does not. Now a test looks for anything that would
  stay.

**Most carriers would have been blocked by mistake.** *Seen in the first `make contract` against the
real portal.* The test asked for fifty numbers in a row and expected an active carrier among them.
There was none. The query was right and the expectation wrong: the federal register that opened in May
2026 does not list most of the older carriers. It has 145,737 of the 379,061 that the closed one showed
as authorized. Of ten carriers that the government's own lookup called authorized in December 2026, it
has three, and the closed register has all ten. Version 0.1.0 would have blocked the other seven as
"not registered". Now the closed register is asked as well, and a carrier that only it lists goes to a
person. Test: `test_a_carrier_the_current_register_misses_goes_to_a_person`.

**Three more assumptions about the federal data were wrong.** *Seen right after, by letting the portal
count all its rows instead of looking at a few.*

- 295 suspension notices do not say when they take effect. One of them failed the whole message, so up
  to fifty carriers would have gone unchecked, every day. Such a notice now counts from 30 days after it
  was served, like 99.7% of the others, and a carrier with odd rows no longer holds up the rest.
- For 5,009 active carriers the register states a required insurance of $0, and 441 of them have $0 on
  file. That passed as enough. Now the federal minimum of $300,000 always applies.
- About 950 carriers still have a policy in the list that another one has replaced. An old certificate
  with new dates on it would have matched. Now only the newest policy of a layer counts, which is also
  how the register adds up its own total.

`make contract` was wrong in the same way as the code: it looked at a few rows and hoped they were
typical. Now it lets the portal count every row that would surprise the code, and takes its carriers
from the portal's own answer.

**A closed database looked like a bug of ours.** *Seen in the database drill.* The API answered 500
instead of 503, so clients would not have tried again, and the person on call would have looked for a
bug. Cause: only a connection lost in the middle was treated as an outage. A server that refuses new
connections, because it is full, starting or closed, reports that as an ordinary error. Now every error
that the database standard calls operational is a 503. Test:
`test_a_database_that_takes_no_connections_is_not_an_error_of_ours`.

**One odd event stopped the announcements of every broker.** *Seen in the crash drill,* whose first
version saved an event of a type that does not exist. The publisher turned the type into its own enum,
failed, and failed again on every run. The same could have happened during a release, when the old
version picks up an event of the new one. Now the publisher passes the type on as it is, and the
database accepts only known types. Tests: `test_the_publisher_passes_on_a_type_it_does_not_know`,
`test_an_event_of_no_known_type_is_not_saved`.

**An uploaded certificate was never read.** *Seen in the first run of `make smoke`.* The certificate
stayed at `awaiting_upload` while the message went to the dead letters. Cause: S3 names an object's
version in its event, and the emulator leaves it out. Now the function asks S3 for the version when the
event has none.

**The tests broke the running stack.** Both used the same two database roles, and the tests gave them
new passwords. Now each test run has its own roles and removes them.

**A release could not have been undone.** *Seen while writing the runbook.* The migration step of an
older version fails when the database is at a revision it does not know, so going back would have failed
exactly when it was needed. Now it leaves a newer schema alone. Test:
`test_going_back_a_version_leaves_a_newer_schema_alone`.

Two more would only have shown on AWS, and were found by reading the providers' documentation before the
first deployment. GitHub names repositories created after 15 July 2026 differently in the tokens that
let a workflow deploy, so the first deployment would have been refused. And a job that ran every minute
would have kept the database awake all month, which uses up Neon's free hours by about the 17th.
