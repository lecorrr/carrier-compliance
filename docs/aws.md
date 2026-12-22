# Setting it up on AWS

Once, by hand, about half an hour. After that every release is a tag.

What it costs with a few hundred carriers, estimated and not measured: about 1 dollar a month on
AWS, nearly all of it for SQS, because each of the four queues is asked for messages around the
clock. PostgreSQL stays within Neon's free plan. Reading a certificate costs well under a cent.

An account on AWS's Free plan is enough. Two things to know about it:

- Do not create an AWS Organization, and do not set up IAM Identity Center, which may create one. That
  moves the account to the Paid plan at once, and there is no way back.
- AWS refuses some services on it, even CodeDeploy, which its own list includes. The stacks do without
  that one, and `make preflight` asks about all the others.

You need: an AWS account, the [AWS CLI](https://docs.aws.amazon.com/cli/) 2.32 or newer, a
[Neon](https://neon.com) account, an [OpenAI](https://platform.openai.com) account, and this
repository on GitHub with the [GitHub CLI](https://cli.github.com) signed in.

## 1. The account

In the AWS console, turn on two-step sign-in for the root user. Then make a user for yourself: IAM,
Users, Create user, with access to the console. Choose "I want to create an IAM user" and attach
`AdministratorAccess` directly. Give this user two-step sign-in too, and work as this user from now on.

Sign in on your machine. It asks for the region, here `eu-central-1` for Frankfurt, and opens the
browser, where you choose the new user. No key is stored, and after twelve hours at most you sign in
again.

```bash
aws login
```

Then see what the account may do. This changes nothing, and it lists what is left to do here, so it
is worth running again after each step:

```bash
make install bundle preflight
```

```
account    111122223333 in eu-central-1, signed in as user/you
plan       FREE, 97.50 USD of credits left, until 2027-05-25
functions  10 at a time, the stacks need 10
services   all 14 answer
bootstrap  to do: npx cdk bootstrap -c stage=prod
secrets    to do: make secrets (missing: owner_database_url, database_url, ...)
```

Prepare the account for the CDK. This creates a bucket and the roles that deployments use.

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

The next command creates the role. It lists the rights it is about to give and asks for a `y`:

```bash
npx cdk deploy carrier-compliance-prod-pipeline -c stage=prod -c github_repository="$REPOSITORY"
```

If the account already has a GitHub identity provider, this stops with "already exists": an
account can have only one. Remove the old one first if nothing uses it.

In the repository's settings, under Environments, create `aws`. Require your own review and allow
only tags `v*`. Then:

```bash
gh variable set AWS_REGION --env aws --body "$(aws configure get region)"
```

```bash
gh variable set AWS_DEPLOY_ROLE_ARN --env aws --body "$(aws cloudformation describe-stacks --stack-name carrier-compliance-prod-pipeline --query 'Stacks[0].Outputs[0].OutputValue' --output text)"
```

```bash
gh variable set ALARM_EMAIL --env aws --body you@example.com
```

## 6. The first release

```bash
git tag v0.1.2
```

```bash
git push origin v0.1.2
```

The deploy workflow runs all checks, waits for your review, deploys, and asks the new API whether
it is ready. AWS then sends an email to confirm that you want the alarms: open its link, or none of
them reaches you.

If it fails, the runbook has a page: [A release failed](runbook.md#a-release-failed). Nothing is left
behind that would stop the next attempt.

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
