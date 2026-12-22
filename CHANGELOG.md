# Changelog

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
