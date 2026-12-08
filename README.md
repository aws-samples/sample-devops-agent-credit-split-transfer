# AWS Ops Agent (formerly AWS DevOps Agent) credit split and transfer

> **Important:** This is a sample project for demonstration purposes only. It is not intended for production use without thorough review, testing, and hardening.

**When to use this.** Use this when credit sharing is disabled on the payer account. AWS Ops Agent credits are issued to the payer account, but the usage happens in linked accounts, so the credits can expire unused. This automation splits the credit and transfers the portions to the linked accounts that incurred the usage.

A Python 3.13 AWS Lambda function, deployed with AWS SAM, that splits eligible AWS Ops Agent (formerly AWS DevOps Agent) credits and transfers the portions to linked accounts based on their usage. It runs on a monthly schedule. Without configuration it runs in `DRY_RUN` mode and changes no credit.

Requires boto3 1.44.5 or later (pinned to 1.44.6 in `requirements.txt`).

## Limits

These limits come from the Billing `SplitCredit` API and are fixed in code.

- **Minimum portion: 100 USD.** Every new credit from a split must be at least 100 USD.
  - When the credit covers the expected usage of the selected accounts, an account whose expected usage is below 100 is raised to 100. If the balance can't cover those raised amounts, the lowest-usage account is dropped (reason `insufficient balance for the minimum portion`) until it can.
  - When the credit is smaller than the expected usage, it is shared in proportion to usage. If any share is below 100, the lowest-usage account is dropped (reason `share below minimum portion`) and the shares are recomputed.
  - Dropped accounts get nothing from that credit and appear in the CSV with their reason.
- **Credits below 200 USD are not split.** They can't make two portions of 100, so the whole credit is transferred to the account with the highest usage.
- **At most 99 portions per split.** A credit family (the original credit plus every credit split from it) can hold 100 credits, so one split creates at most 99 new credits. That means one credit can serve at most 99 linked accounts. A Remainder portion kept by the management account also counts toward the 99. When 99 accounts already get a portion, the leftover is added to the accounts with the highest usage instead. Accounts beyond the limit are skipped with the reason `account cap`.
- **One split per credit.** The function never splits a credit created by an earlier split. A split can't be undone.

`MaxAccounts` (1 to 99) can lower the number of accounts per credit, but can't raise it above 99.

## Run the tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

`requirements-dev.txt` adds pytest and Hypothesis to the runtime requirements. The tests use fakes and make no AWS calls.

## Deploy

Run both commands in the management account of the organization. Any commercial Region works; the function always calls the Billing and Cost Explorer APIs in us-east-1.

```bash
sam build
sam deploy --guided
```

The function uses `BuildMethod: makefile`. `sam build` runs the `build-CreditSplitFunction` target of the `Makefile`, which packages only `devops_agent_credit_split.py`, `allocation.py` and the pinned boto3/botocore from `requirements.txt`. Tests and dev files are left out.

Parameters (set with `--parameter-overrides` or in the guided prompts):

| Parameter | Default | Meaning |
|---|---|---|
| `ScheduleExpression` | `cron(0 12 L-1 * ? *)` | When the schedule fires (UTC). The default is the second-to-last day of each month. |
| `CreditNamePrefix` | `DevOps Agent` | Description prefix of eligible credits. Credit descriptions still start with `DevOps Agent`, even though the service is now AWS Ops Agent. |
| `CreditType` | `Promotion` | Eligible credit type |
| `ServiceName` | `AWSDevOpsAgent` | Service code used for the usage query. It has not changed with the rename to Ops Agent. |
| `UsageDelta` | `10` | Expected usage growth in percent (0 to 100) |
| `MaxAccounts` | `99` | Maximum accounts per credit (1 to 99) |
| `RetryLimit` | `3` | Retries for AWS calls (0 to 10) |
| `RunMode` | `DRY_RUN` | Mode of scheduled runs (`DRY_RUN` or `EXECUTE`) |
| `LogLevel` | `INFO` | Log level (`DEBUG`, `INFO`, `WARN`, `ERROR`). Logs are JSON in the function's log group. `DEBUG` adds the account ranking and each planned portion. |

Stack outputs: `FunctionArn`, `ReportLocation` (`s3://<bucket>/reports/`), `TableName`, `NotificationTopicArn`. Subscribe to the topic to get the run summary.

## Invoke a manual run

Both fields are optional. `targetMonth` is `YYYY-MM`, not in the future, and defaults to the current month. `runMode` overrides the `RunMode` parameter.

Dry run:

```bash
aws lambda invoke --function-name <FunctionArn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"runMode":"DRY_RUN"}' out.json
```

Execute:

```bash
aws lambda invoke --function-name <FunctionArn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"runMode":"EXECUTE"}' out.json
```

To process a specific month, add it to the payload, for example `{"targetMonth":"2026-10","runMode":"DRY_RUN"}`. An invalid `targetMonth` or `runMode` is rejected with `invalid parameter: <name>` and nothing runs. A `DRY_RUN` runs the planning and the Billing dry-run checks, makes no real split or transfer, and writes no state.

## Review before you execute

1. Invoke a `DRY_RUN` for the month.
2. Open the CSV at `reports/<targetMonth>/<runId>.csv` in the report bucket (the JSON report sits next to it, and the SNS summary lists both locations). Check each planned portion, the destination account, and the accounts that were skipped with their reasons.
3. If the plan is correct, invoke the same event with `"runMode":"EXECUTE"`. The plan is computed again from current data, so it can differ from the dry run if usage or the balance changed. A repeated `EXECUTE` for the same month skips credits that are already split and transferred.

## Cost

Expect about 1 USD a month in the first year, mostly the KMS customer managed key. Key rotation raises that to about 2 USD a month after the first rotation and 3 USD after the second. This estimate uses prices checked in November 2026 for us-east-1 and assumes two runs a month (a `DRY_RUN` and an `EXECUTE`).

| Item | Use per month | Cost |
|---|---|---|
| Cost Explorer `GetCostAndUsage` | 1 to 2 paginated requests per run | 0.01 USD per request, about 0.02 to 0.04 USD |
| KMS customer managed key | 1 key, rotated yearly | 1.00 USD a month, 2.00 USD after the first rotation, 3.00 USD after the second; requests fall within the free tier of 20,000 a month |
| EventBridge Scheduler | 1 invocation | Within the free tier of 14 million a month |
| Lambda, DynamoDB (on-demand, point-in-time recovery), S3 reports, SNS, CloudWatch Logs | Under a minute of compute, a few small items and files, a few messages and log lines | Fractions of a cent |

Each extra manual run adds about 0.01 to 0.02 USD for Cost Explorer. The KMS free tier is shared by the whole account; if other workloads use it up, KMS requests cost 0.03 USD per 10,000. 

Sources: [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is), [KMS pricing](https://aws.amazon.com/kms/pricing/), [EventBridge pricing](https://aws.amazon.com/eventbridge/pricing/).

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
