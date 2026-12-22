# carrier-compliance

A US freight broker may only give a load to a trucking company that holds federal operating
authority and is insured. Authority gets suspended, policies lapse and certificates get altered,
so asking once is not enough. This service checks a carrier when it is added and again every day:

- it reads the carrier's authority, insurance filings and suspension notices from the open data of
  the US Department of Transportation;
- it reads the certificate of insurance the carrier sends, with a language model, and compares it
  with what the insurer itself filed;
- it answers `clear`, `review` or `blocked` with the reasons, keeps every check for three years,
  and tells the broker's own system through signed webhooks when an answer changes.

FastAPI on AWS Lambda, PostgreSQL, DynamoDB, SQS, EventBridge and S3, with the infrastructure in
Python (CDK). One command runs all of it on a laptop: the same stacks, deployed to a local AWS
emulator.

```mermaid
flowchart TB
    broker([Broker's system]) -->|adds a carrier| api[API]
    daily([Every day, 09:00 New York]) --> checks
    broker -->|certificate, PDF| s3[(S3)]
    api --> checks[[checks]] --> check[Check]
    dot[(US DOT open data)] --> check
    s3 --> certificates[[certificates]] --> read[Read certificate]
    openai([OpenAI]) --> read
    check -->|changes| bus{{EventBridge}}
    read -->|changes| bus
    bus --> announcements[[announcements]] --> announce[Announce]
    announce --> orders[[orders]] --> deliver[Deliver]
    deliver -->|signed webhook| hook([Broker's webhook])
```

Boxes with double edges are SQS queues, each with a dead-letter queue. API, Check, Read certificate,
Announce and Deliver are Lambda functions. Behind them are PostgreSQL and DynamoDB, left out of the
picture.

## Run it

Needs Linux on x86-64, Docker with Compose, [uv](https://docs.astral.sh/uv/) 0.11 and Node 22 or
newer.

```bash
make env install
make up        # PostgreSQL, the AWS emulator and the CDK stacks, about a minute
make smoke     # plays through the product: sign-up, checks, a certificate, webhooks
make drill     # breaks it in eight ways and watches it recover, about three minutes
```

`make up` prints the address of the API reference. To use it by hand, add a brokerage and follow
the invitation it prints:

```bash
make broker NAME="Acme Freight" EMAIL=you@example.com
```

The local stack uses no outside service. The federal data comes from a stand-in with eight
invented carriers, USDOT 99000001 to 99000008, and certificates are read by a template instead of
a model. `make` lists the other commands.

## What is inside

| | |
|---|---|
| Accounts | Sign-in with rotating refresh tokens, three roles, scoped API keys, invitations. Each broker's data is separated by PostgreSQL row-level security |
| Checks | 18 kinds of finding from federal records, the certificate and the broker's own requirements, in one pure function: `core/rules.py` |
| Certificates | Uploaded straight to S3 with a signed form. A value counts only if it is printed in the document. Accepted without a person only when the insurer's federal filing agrees |
| Webhooks | Signed by the [Standard Webhooks](https://www.standardwebhooks.com/) scheme, seven attempts over about nine hours, a delivery log, no calls to private addresses |
| Infrastructure | Four CDK stacks, least-privilege roles, ten alarms that each open a page of the runbook, releases that check the new version before it gets traffic |
| Pipeline | Every push deploys the real stacks to the emulator, runs the tests, the smoke test and the drills. A tag deploys to AWS without a stored key |

Version 0.1.1 has run on the emulator, and its questions were checked against the real federal
portal, which `make contract` repeats. Not yet done: running it on AWS, and measuring how well the
real model reads (`make evaluate`).

It helps a broker to decide and does not decide in the broker's place:

- The federal register that opened in May 2026 does not list most of the carriers that were
  authorized before. Such a carrier is looked up in the register before it and at best goes to a
  person. It is never cleared automatically.
- The register holds no cargo policies of general freight carriers, so a cargo limit is only as good
  as the certificate it is printed on.

## More

- [ARCHITECTURE.md](ARCHITECTURE.md): modules, data flow, threat model, decisions
- [docs/aws.md](docs/aws.md): setting it up on AWS, step by step, with costs
- [docs/runbook.md](docs/runbook.md): what to do when an alarm rings
- [docs/drills.md](docs/drills.md): what happened in the drills and what they changed

Federal data: [Motus datasets](https://data.transportation.gov/) of the Federal Motor Carrier
Safety Administration, read on demand. No address or phone number is requested. MIT license.
