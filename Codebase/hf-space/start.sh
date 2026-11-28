#!/bin/sh
set -e

# Pull the data (final/, processed/, cache/) from the private dataset on every start, so it never ends up in the
# public image. DATA_REPO is a Space variable and HF_TOKEN a Space secret
python -c "import os; from huggingface_hub import snapshot_download; snapshot_download(os.environ['DATA_REPO'], repo_type='dataset', local_dir='/data', token=os.environ['HF_TOKEN'])"

# Single worker on purpose: more workers multiply memory use
HF_HUB_OFFLINE=1 exec uvicorn --app-dir src api.main:app --host 0.0.0.0 --port 8000 --workers 1
