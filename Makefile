# SAM build helper (Metadata BuildMethod: makefile). Packages only the runtime
# modules plus the pinned boto3/botocore that include the Billing credit APIs,
# and excludes tests, caches and dev files.
build-CreditSplitFunction:
	cp devops_agent_credit_split.py allocation.py "$(ARTIFACTS_DIR)/"
	python3 -m pip install -r requirements.txt -t "$(ARTIFACTS_DIR)" --upgrade --no-compile
