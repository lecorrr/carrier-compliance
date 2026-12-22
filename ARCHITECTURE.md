# Architecture

## Modules

| Package | Owns | May use |
|---|---|---|
| `core` | The rules: what a record, a certificate and a broker's requirements add up to. Names, tokens, signatures, retry times. No files, network, database or clock | nothing here |
| `federal` | The federal register, current and previous, in four datasets: query, columns, parsing | `core` |
| `reader` | Text from a PDF, and a certificate from the text: with OpenAI, or with a template for the invented ones | `core` |
| `db` | PostgreSQL: tables, queries, row-level security | `core` |
| `aws` | S3, SQS, EventBridge, DynamoDB, Parameter Store, logs and metrics | `core` |
| `security` | Passwords, access tokens, encryption of webhook secrets | `core` |
| `outbound` | Posts to addresses that customers chose | `core` |
| `services` | The use cases, each in one place: adding a carrier, a check, a reading, a delivery | all above |
| `container` | Builds the services from the settings, each part on first use | all above |
| `api` | HTTP: routes, permissions, error format | `services`, `container` |
| `entrypoints` | One handler per Lambda function | all above |

The adapters (`federal` to `outbound`) do not import each other. `make check` enforces both tables
with import-linter. Beside the package: `infra` (CDK), `samples` (invented carriers and
certificates, the federal stand-in), `scripts` (local stack, deployment, drills).

## How a carrier gets its status

1. `POST /v1/carriers` saves the carrier as `unchecked` and puts its USDOT number on the checks
   queue. The daily run at 09:00 New York time puts every watched number there, 50 to a message,
   each number once however many brokers watch it.
2. The check function asks the federal register for all numbers of a message in four queries, one
   per dataset, and keeps the records in DynamoDB.
3. For each broker that watches a number, `core.rules.assess` turns the record, the accepted
   certificate and the broker's requirements into findings. The worst finding sets the status.
4. Only if the findings changed does the carrier get a new `revision` and an event. The check itself
   always goes into the history.

A record is judged as a whole. When the register does not answer, or answers in a new format, the
carrier keeps its last status and the time of its last check; it never turns into "not registered"
because a query failed. After 26 hours without a check an alarm rings.

Nor does it turn into "not registered" only because the current register does not list it. That
register opened in May 2026 and has 145,737 of the 379,061 carriers the previous one showed as
authorized. So the previous one is asked as well. If it showed an active authority, the carrier goes
to a person, with the address of the government's own lookup. If it did not, or never heard of the
number, the carrier is blocked: authorities granted since then do appear in the current register.

## How a certificate is read

1. The API returns a form signed for one S3 key, one content type and at most 10 MB, valid for 15
   minutes. The file never passes through the API.
2. S3 announces the object. The first file to arrive is the certificate's file for good, by its S3
   version; the form cannot be used to swap it later.
3. The text goes to the model with a fixed schema for the answer. A scan without text goes to a
   person, unread.
4. Every value has to be printed in the document, or it goes to a person. That catches what a model
   makes up, not what it takes from the wrong line.
5. It is accepted without a person only when the insured name matches the federal record and the
   auto liability policy, number and insurer, is the one the insurer itself filed.

## How a change reaches the customer

The event is saved in the same transaction as the change (`outbox_events`) and published right after
it. If the process dies in between, the next change of any broker or the half-hourly run publishes
it, so an event may arrive twice and never not at all. EventBridge hands it to the announcements
queue, which makes one order per endpoint, so a receiver that is down delays nobody else.

Receivers get the same `webhook-id` on every attempt, to drop repeats, and a `revision`, to drop a
late older message.

## Where data lives

| Store | What | Why there |
|---|---|---|
| PostgreSQL | Brokers, users, keys, carriers with their current findings, certificates, webhook endpoints, outbox, audit trail | Relations, transactions, and separation of brokers by the database itself |
| DynamoDB, one table | Federal records (7 days), check history (3 years), delivery log and work done once (30 days), rate limits (minutes) | Read only by key, written often, and removed by its own expiry |
| S3 | Certificates, every version (3 years) | Files |
| Parameter Store | Five secrets | Encrypted, free, and readable per function |

## When something fails

| Failure | What happens |
|---|---|
| The federal register or OpenAI is down | The message returns to its queue: after 1, 5, 15 and 30 minutes |
| The answer has a new format, a message is broken, a setting is wrong | Waiting would not help: five quick attempts, then the dead-letter queue and an alarm |
| One message of a batch fails | Only that one returns |
| The federal rows of one carrier make no sense | The other carriers of its message are checked. It goes into a message of its own, and that one fails as above |
| The previous federal register disappears from the portal | The checks go on. A carrier the current one does not list goes to a person |
| A message or an upload event arrives twice | Expensive work is claimed in DynamoDB first, with a lease, and is done once |
| A customer's webhook fails | Seven attempts: after 30 s, 2, 10 and 30 minutes, 2 and 6 hours. Then "gave up" in the delivery log, without an alarm, because it is not ours to repair |
| PostgreSQL is unreachable | The API answers 503 with `Retry-After`; messages return to their queues |
| A new version cannot start, or cannot reach its database | It gets no traffic, and CloudFormation undoes the release |

`docs/drills.md` shows most of these happening.

## Threat model

Who sends what: people and machines of brokers call the API; carriers write the certificates; the
federal portal and OpenAI answer; customers choose addresses that we call.

| Threat | Decision |
|---|---|
| A broker reaches another broker's data through an id | Each request runs in a transaction bound to the broker in its token, and PostgreSQL shows only that broker's rows. The application's role is no owner of the tables and is refused if it could get around this. Tests ask for every kind of object across brokers; the answer is 404 |
| A new route without a permission check | Tests walk all routes and expect 401 without a token and 403 with the wrong role |
| Guessing passwords | Argon2id, 15 characters or more, limits per address and per account, the same answer and time for an unknown account |
| A stolen refresh token | It works once. Using an old one ends the whole session |
| A stolen API key | It can never decide on a certificate, invite people or manage webhooks |
| An altered or invented certificate | Accepted without a person only if the insurer's federal filing has the same policy and no newer one has replaced it. The cargo limit has no such filing and rests on the certificate |
| A certificate with instructions for the model | The model has no tools and fills in a form. The values are checked against the page, and the federal comparison does not involve the model. `make evaluate` includes such pages |
| A webhook address inside AWS or on localhost | Only public addresses are called, over the address that was checked, so a changed DNS answer does not help. No redirects are followed |
| Forged webhooks at the customer | HMAC signature with a secret per endpoint, encrypted in the database with AES-256-GCM |
| Somebody on GitHub deploys to the account | The role trusts one repository, by its number, and one protected environment. No key is stored |
| A poisoned package | Locked with hashes, new releases wait seven days, no install scripts, an audit on every push |

Accepted: the API has no separate firewall (AWS WAF costs more than everything else here together);
the gateway limits all callers together to 20 requests a second.

## Decisions

- **Lambda outside a VPC, PostgreSQL from Neon over the internet.** A database inside a VPC would
  need a NAT gateway or endpoints for each AWS service, for about 30 dollars a month or more. The
  connection is encrypted and the server's certificate is always verified. Where there is a budget,
  or a rule against this: RDS in a VPC. The code would only see another `database_url`.
- **A direct connection, no pooler.** At most ten functions run at once, each with one connection.
- **The outbox job runs every 30 minutes, not every minute.** Each run wakes the database, and Neon
  counts the hours it is awake. It only matters after a crash.
- **One bundle for all functions.** What was tested together is deployed together. Each function
  still has its own role and gets only its own secrets.
- **No LangChain, no agent.** One call with a fixed answer format does the job.
- **No Redis or Celery.** SQS, DynamoDB and Lambda cover what they would do here.
- **SQS between EventBridge and the functions.** EventBridge alone retries for a day and then drops
  the event; the queue keeps it, shows how many wait and lets a batch be replayed.
- **Two at a time per queue.** A new AWS account may run ten functions at once. This leaves room for
  the API.
- **A new version is asked before it gets traffic, and there is no canary.** CloudFormation puts the
  question to it (`Custom::VersionCheck`) and moves the traffic only after a yes. With a few requests a
  minute, a tenth of them on the new version for five minutes would show nothing. CodeDeploy, which
  does that, is also refused to accounts on AWS's Free plan.
- **MiniStack as the emulator.** Free, no account, installed from PyPI. LocalStack's image needs an
  account since March 2026.

## Adding to it

- A new finding: a function in `core/rules.py` and its tests. Nothing else.
- A new federal dataset: a `Dataset` in `federal/client.py`, its columns, its parsing in
  `federal/parse.py`, and the same rows in `samples/world.py`.
- Another model provider: a class with `read(text)` next to `reader/openai_reader.py`, chosen in
  `container.py`. Run `make evaluate` before and after.
- A new event type: the migration that allows it first, then `core/events.py`.
- A new column: add it as nullable, release, fill it, and only then rely on it. The previous version
  must keep working on the new schema, or going back is no longer possible.
