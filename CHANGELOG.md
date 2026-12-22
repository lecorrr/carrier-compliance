# Changelog

## 0.1.1

The first `make contract` against the real federal portal failed, and showed that the code took things
for granted that the real data does not keep to. `docs/drills.md` has the story.

- A carrier that the current federal register does not list is looked up in the one that was closed in
  May 2026. If that one showed an active authority, the carrier goes to a person with the new finding
  `register_entry_missing`. Version 0.1.0 blocked it as `not_registered`.
- A suspension notice without a date takes effect 30 days after it was served. In 0.1.0 it failed the
  check of every carrier in the same message.
- A carrier whose federal rows make no sense fails alone.
- The insurance on file has to reach the federal minimum of $300,000 even if the register states no
  requirement.
- A policy that another one has replaced no longer confirms a certificate.
- `make contract` checks every row of the four datasets.
- `make up` replaces the federal stand-in of an earlier version that is still running.

There is no migration. The first daily run after the update corrects the statuses, and every change
reaches the webhooks.

## 0.1.0

The first version, run on the local stack only.

- Accounts: brokerages with separate data, sign-in with rotating refresh tokens, roles, scoped API
  keys, invitations, an audit trail.
- Checks of carriers against three federal datasets, when they are added and every day.
- Certificates of insurance: upload to S3, reading with OpenAI, comparison with the document and with
  the insurer's federal filing, review by a person.
- Signed webhooks with retries and a delivery log.
- AWS infrastructure in Python (CDK): Lambda, HTTP API, SQS, EventBridge, DynamoDB, S3, ten alarms,
  gradual releases, deployment from GitHub without a stored key.
- `make up` runs all of it on a laptop; `make smoke` and `make drill` check it; `make evaluate`
  measures the reading by the real model.
