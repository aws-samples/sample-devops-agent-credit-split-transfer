"""Static checks of template.yaml (Requirements 10.1, 10.2, 10.3)."""
from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"


class _CfnLoader(yaml.SafeLoader):
    pass


def _intrinsic(loader, suffix, node):
    name = "Fn::" + suffix if suffix not in ("Ref", "Condition") else suffix
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {name: value}


_CfnLoader.add_multi_constructor("!", _intrinsic)


@pytest.fixture(scope="module")
def template():
    with TEMPLATE.open() as fh:
        # _CfnLoader is a SafeLoader subclass, so this is safe YAML loading.
        return yaml.load(fh, Loader=_CfnLoader)  # nosec B506


@pytest.fixture(scope="module")
def resources(template):
    return template["Resources"]


def _of_type(resources, rtype):
    return {k: v for k, v in resources.items() if v["Type"] == rtype}


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _role_statements(resources):
    roles = _of_type(resources, "AWS::IAM::Role")
    assert len(roles) == 1, "exactly one IAM role expected (Req 10.1)"
    role = next(iter(roles.values()))["Properties"]
    assert "Policies" not in role, "inline policies are not allowed (IAM_NO_INLINE_POLICY_CHECK)"
    policies = _of_type(resources, "AWS::IAM::ManagedPolicy")
    assert len(policies) == 1, "exactly one managed policy expected"
    policy = next(iter(policies.values()))
    assert policy["Properties"]["Roles"] == [{"Ref": "FunctionRole"}]
    return policy["Properties"]["PolicyDocument"]["Statement"]


# ---- Requirement 10.3: no public endpoint, no outside invocation ----

FORBIDDEN_TYPES = {
    "AWS::Lambda::Url",
    "AWS::Lambda::Permission",
    "AWS::Serverless::Api",
    "AWS::Serverless::HttpApi",
    "AWS::ApiGateway::RestApi",
    "AWS::ApiGatewayV2::Api",
}


def test_no_api_gateway_or_function_url_resources(resources):
    found = {k for k, v in resources.items() if v["Type"] in FORBIDDEN_TYPES}
    assert not found, f"public endpoint / invoke resources present: {found}"
    assert not [k for k, v in resources.items() if v["Type"].startswith(("AWS::ApiGateway", "AWS::ApiGatewayV2"))]


def test_function_has_no_url_config_or_api_events(resources):
    functions = _of_type(resources, "AWS::Serverless::Function")
    assert functions
    for name, fn in functions.items():
        props = fn["Properties"]
        assert "FunctionUrlConfig" not in props, name
        for ev_name, ev in (props.get("Events") or {}).items():
            assert ev["Type"] not in {"Api", "HttpApi"}, f"{name}.{ev_name}"
            assert ev["Type"] in {"Schedule", "ScheduleV2"}, f"{name}.{ev_name}"


def test_role_trust_limited_to_lambda_in_own_account(resources):
    role = next(iter(_of_type(resources, "AWS::IAM::Role").values()))["Properties"]
    for stmt in role["AssumeRolePolicyDocument"]["Statement"]:
        assert stmt["Principal"] == {"Service": "lambda.amazonaws.com"}
        assert stmt["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


# ---- Requirement 10.2: encryption at rest ----

def test_bucket_blocks_all_public_access(resources):
    buckets = _of_type(resources, "AWS::S3::Bucket")
    assert buckets
    for name, b in buckets.items():
        cfg = b["Properties"]["PublicAccessBlockConfiguration"]
        for key in ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets"):
            assert cfg.get(key) is True, f"{name}.{key}"


def test_bucket_uses_encryption_at_rest(resources):
    for name, b in _of_type(resources, "AWS::S3::Bucket").items():
        rules = b["Properties"]["BucketEncryption"]["ServerSideEncryptionConfiguration"]
        assert rules
        for rule in rules:
            sse = rule["ServerSideEncryptionByDefault"]
            if name == "LogBucket":
                # S3 server access log delivery requires SSE-S3 on the destination.
                assert sse["SSEAlgorithm"] == "AES256", name
            else:
                assert sse["SSEAlgorithm"] == "aws:kms", name
                assert sse["KMSMasterKeyID"] == {"Fn::GetAtt": "DataKey.Arn"}, name


def test_buckets_are_versioned_and_object_locked(resources):
    for name, b in _of_type(resources, "AWS::S3::Bucket").items():
        props = b["Properties"]
        assert props["VersioningConfiguration"]["Status"] == "Enabled", name
        assert props["ObjectLockEnabled"] is True, name
        lock = props["ObjectLockConfiguration"]
        assert lock["ObjectLockEnabled"] == "Enabled", name
        retention = lock["Rule"]["DefaultRetention"]
        assert retention["Mode"] in {"GOVERNANCE", "COMPLIANCE"}, name
        assert retention.get("Days") or retention.get("Years"), name


def test_bucket_policies_deny_non_tls_with_boolean_condition(resources):
    for name in ("ReportBucketPolicy", "LogBucketPolicy"):
        statements = resources[name]["Properties"]["PolicyDocument"]["Statement"]
        deny = next(s for s in statements if s["Sid"] == "DenyNonTls")
        assert deny["Effect"] == "Deny"
        assert deny["Principal"] == "*"
        assert deny["Action"] == "s3:*"
        assert deny["Condition"]["Bool"]["aws:SecureTransport"] is False


def test_report_bucket_access_logging_goes_to_log_bucket(resources):
    report = resources["ReportBucket"]["Properties"]
    assert report["LoggingConfiguration"] == {
        "DestinationBucketName": {"Ref": "LogBucket"},
        "LogFilePrefix": "access-logs/",
    }
    log_policy = resources["LogBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    allow = next(s for s in log_policy if s["Sid"] == "S3ServerAccessLogsPolicy")
    assert allow["Principal"] == {"Service": "logging.s3.amazonaws.com"}
    assert allow["Action"] == "s3:PutObject"
    assert allow["Condition"]["ArnLike"]["aws:SourceArn"] == {"Fn::GetAtt": "ReportBucket.Arn"}
    assert allow["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def test_table_uses_kms_encryption(resources):
    tables = _of_type(resources, "AWS::DynamoDB::Table")
    assert tables
    for name, t in tables.items():
        sse = t["Properties"]["SSESpecification"]
        assert sse["SSEEnabled"] is True, name
        assert sse["SSEType"] == "KMS", name
        assert sse["KMSMasterKeyId"] == {"Fn::GetAtt": "DataKey.Arn"}, name


def test_customer_managed_key_encrypts_state_reports_topic_and_logs(resources):
    keys = _of_type(resources, "AWS::KMS::Key")
    assert keys
    for name, key in keys.items():
        assert key["Properties"]["EnableKeyRotation"] is True, name
    assert resources["NotificationTopic"]["Properties"]["KmsMasterKeyId"] == {"Fn::GetAtt": "DataKey.Arn"}
    assert resources["FunctionLogGroup"]["Properties"]["KmsKeyId"] == {"Fn::GetAtt": "DataKey.Arn"}


# ---- Requirement 10.1: IAM policy ----

ALLOWED_ACTIONS = {
    "billing:GetCredits",
    "billing:SplitCredit",
    "billing:TransferCredit",
    "ce:GetCostAndUsage",
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:Query",
    "s3:PutObject",
    "sns:Publish",
    "logs:CreateLogStream",
    "logs:PutLogEvents",
    "kms:Decrypt",
    "kms:GenerateDataKey",
}


def test_policy_actions_match_requirement(resources):
    actions = set()
    for stmt in _role_statements(resources):
        assert stmt["Effect"] == "Allow"
        actions.update(_as_list(stmt["Action"]))
    assert actions <= ALLOWED_ACTIONS, f"unexpected actions: {actions - ALLOWED_ACTIONS}"
    # every required family is present
    for required in (
        "billing:GetCredits", "billing:SplitCredit", "billing:TransferCredit",
        "ce:GetCostAndUsage", "s3:PutObject", "sns:Publish",
    ):
        assert required in actions
    assert any(a.startswith("dynamodb:") for a in actions)
    assert any(a.startswith("logs:") for a in actions)
    assert {"kms:Decrypt", "kms:GenerateDataKey"} <= actions


def test_policy_has_no_wildcard_actions(resources):
    for stmt in _role_statements(resources):
        for action in _as_list(stmt["Action"]):
            assert "*" not in action, action


def test_policy_resources_scoped_except_billing_and_ce(resources):
    for stmt in _role_statements(resources):
        actions = _as_list(stmt["Action"])
        resource = stmt["Resource"]
        if all(a.startswith(("billing:", "ce:")) for a in actions):
            assert resource == "*"  # these APIs do not support resource-level scoping
            continue
        for r in _as_list(resource):
            assert r != "*", stmt.get("Sid")
        if actions == ["s3:PutObject"]:
            text = str(resource)
            assert text.endswith("/reports/*'}") or "reports/*" in text


def test_policy_has_no_notaction_or_notresource(resources):
    for stmt in _role_statements(resources):
        assert "NotAction" not in stmt and "NotResource" not in stmt
