# Setting it up on AWS

Once, by hand, about half an hour. After that every release is a tag.

What it costs with a few hundred carriers, estimated and not measured: about 1 dollar a month on
AWS, nearly all of it for SQS, because each of the four queues is asked for messages around the
clock. PostgreSQL stays within Neon's free plan. Reading a certificate costs well under a cent.

You need: an AWS account with the [AWS CLI](https://docs.aws.amazon.com/cli/) signed in, a
[Neon](https://neon.com) account, an [OpenAI](https://platform.openai.com) account, and this
repository on GitHub with the [GitHub CLI](https://cli.github.com) signed in.

## 1. The account

Turn on two-step sign-in for the root user and work as another user. Then choose the region; the
rest of this page uses Frankfurt.

```bash
export AWS_REGION=eu-central-1
```

```bash
aws sts get-caller-identity
```

Prepare the account for the CDK. This creates a bucket and the roles that deployments use.

```bash
make install bundle
```

```bash
npx cdk bootstrap -c stage=prod
```

## 2. PostgreSQL

In Neon: a new project, PostgreSQL 18, region AWS Europe Central 1 (Frankfurt). Under Connect, turn
connection pooling off and copy the connection string.

## 3. The model

In OpenAI: a project of its own, a monthly budget limit of a few dollars, and an API key for it.
See how well the model reads before relying on it:

```bash
make evaluate
```

## 4. The secrets

This asks for the connection string and the OpenAI key without showing them, creates the
application's own database role, makes up the two keys and stores all five in Parameter Store.

```bash
make secrets
```

Keep a copy of `sealing_key` in a password manager. Without it the webhook secrets in the database
cannot be read.

```bash
aws ssm get-parameter --with-decryption --name /carrier-compliance/prod/sealing_key --query Parameter.Value --output text
```

## 5. GitHub may deploy

The role on AWS trusts this repository by its numbers. Ask GitHub for them:

```bash
REPOSITORY=$(gh api repos/{owner}/{repo} --jq '"\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"'); echo "$REPOSITORY"
```

```bash
npx cdk deploy carrier-compliance-prod-pipeline -c stage=prod -c github_repository="$REPOSITORY"
```

If the account already has a GitHub identity provider, this stops with "already exists": an
account can have only one. Remove the old one first if nothing uses it.

In the repository's settings, under Environments, create `aws`. Require your own review and allow
only tags `v*`. Then:

```bash
gh variable set AWS_REGION --env aws --body "$AWS_REGION"
```

```bash
gh variable set AWS_DEPLOY_ROLE_ARN --env aws --body "$(aws cloudformation describe-stacks --stack-name carrier-compliance-prod-pipeline --query 'Stacks[0].Outputs[0].OutputValue' --output text)"
```

```bash
gh variable set ALARM_EMAIL --env aws --body you@example.com
```

## 6. The first release

```bash
git tag v0.1.0
```

```bash
git push origin v0.1.0
```

The deploy workflow runs all checks, waits for your review, deploys, and asks the new API whether
it is ready. AWS then sends an email to confirm that you want the alarms: open its link, or none of
them reaches you.

## 7. The first broker

```bash
make broker STAGE=prod NAME="Acme Freight" EMAIL=you@example.com
```

## 8. Watching it from outside

Point an uptime monitor at `/health/live`. Not at `/health/ready`, which wakes the database each
time and would use up Neon's free hours.

## Removing it

The table and the bucket are kept on purpose when their stack goes; delete them by hand if you are
sure.

```bash
npx cdk destroy carrier-compliance-prod-service carrier-compliance-prod-ops carrier-compliance-prod-pipeline -c stage=prod -c github_repository=x@1/x@1
```
