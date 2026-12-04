#!/bin/bash
# DropZone app server setup for Amazon Linux 2023, used as EC2 user data in the
# launch template. It runs once, as root, the first time each server boots:
# installs Python and git, downloads the app from GitHub, and starts it with Gunicorn.
#
# Fill in the values below before pasting this into the launch template.
# None of them is a password: the app reads the database password and the seller
# key from Secrets Manager at startup, using the server's IAM role.
set -euxo pipefail

REPO_URL="https://github.com/mathewq315/dropzone.git"
DB_HOST="dropzone-db.ce960ka28k0k.us-east-1.rds.amazonaws.com"
DB_SECRET_ARN="arn:aws:secretsmanager:us-east-1:352183399734:secret:rds!db-5bcc10d1-bd10-4f34-affe-f8a65060a04e-TVZXoD"
# ARN of the "dropzone/seller" secret (key: seller_key). Leave empty to turn the seller side off.
SELLER_SECRET_ARN="arn:aws:secretsmanager:us-east-1:352183399734:secret:dropzone/seller-VkTpXs"

dnf install -y python3.12 python3.12-pip git

useradd --system --no-create-home --shell /sbin/nologin dropzone || true

git clone --depth 1 "$REPO_URL" /opt/dropzone
python3.12 -m venv /opt/dropzone/venv
/opt/dropzone/venv/bin/pip install --no-cache-dir -r /opt/dropzone/requirements.txt

cat > /etc/dropzone.env <<EOF
DB_HOST=$DB_HOST
DB_NAME=dropzone
DB_SECRET_ARN=$DB_SECRET_ARN
SELLER_SECRET_ARN=$SELLER_SECRET_ARN
AWS_REGION=us-east-1
EOF

cat > /etc/systemd/system/dropzone.service <<'EOF'
[Unit]
Description=DropZone Flask app (Gunicorn)
After=network-online.target
Wants=network-online.target

[Service]
User=dropzone
WorkingDirectory=/opt/dropzone
EnvironmentFile=/etc/dropzone.env
ExecStart=/opt/dropzone/venv/bin/gunicorn --workers 3 --threads 4 --bind 0.0.0.0:8000 --access-logfile - app:app
Restart=always

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now dropzone
