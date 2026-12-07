#!/usr/bin/env bash
# One-time (and re-runnable) setup for an Ubuntu 22.04/24.04 EC2 instance.
#
# Run from the repo folder on the server:
#     cd ~/AccessibilityProblemsChecker && bash deploy/setup.sh
#
# HTTPS (optional, free): point a hostname at this server (e.g. a free DuckDNS name),
# open port 443 in the EC2 security group, then run
#     DOMAIN=team1-pdf.duckdns.org bash deploy/setup.sh
# This gets a Let's Encrypt certificate (renewed automatically) and serves everything
# below at https://<DOMAIN>/ too. Plain http://<server-ip>/ keeps working unchanged, so
# podmates' testers and the registry URLs do not break; browsers that open
# http://<DOMAIN>/ are sent to HTTPS.
#
# Rate limiting (nginx, per client IP): POST /system/process 60 per minute (bursts of
# 30 allowed, 2 at once) and POST /tester/test/run 6 per minute. Over the limit, the
# client gets HTTP 503 with the shared JSON error body (error_code EXTERNAL_SERVICE_UNAVAILABLE) and
# a Retry-After header. A normal tester run stays well under these limits.
#
# Result:
#     http://<server-ip>/system  -> the system  (uvicorn main:app, port 8001)
#     http://<server-ip>/tester  -> the tester  (uvicorn app:app,  port 8002)
#     http://<server-ip>/        -> the web UI  (frontend/, built and served by nginx)
#     http://<server-ip>/system  -> also opens the web UI (at /system/ui/); API docs at /system/docs
# The services start automatically on boot and restart if they crash.
# Re-run this script after you update the code to reinstall and restart.

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="$(id -un)"
VENV="$APP_DIR/.venv"

echo "==> Installing system packages (python, nginx, curl)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip nginx curl

echo "==> Swap (512 MB overflow memory; the t3.micro has 1 GiB RAM)"
# Skipped when any swap is already active or /swapfile exists, so re-runs change nothing.
if [ -z "$(swapon --show --noheadings)" ] && [ ! -f /swapfile ]; then
    sudo fallocate -l 512M /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
    sudo swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
    echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swap.conf > /dev/null
    sudo sysctl -p /etc/sysctl.d/99-swap.conf
fi

echo "==> Creating Python environment in $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$APP_DIR/requirements.txt" -r "$APP_DIR/tester/requirements.txt"

# veraPDF (PDF/UA-1 validator, used by the checks). Optional: if this step fails,
# the service still works and each response says veraPDF was not used.
# Skip it with:  SKIP_VERAPDF=1 bash deploy/setup.sh
VERAPDF_DIR=/opt/verapdf
if [ "${SKIP_VERAPDF:-0}" != "1" ] && [ ! -x "$VERAPDF_DIR/verapdf" ]; then
    echo "==> Installing Java and veraPDF into $VERAPDF_DIR"
    if sudo apt-get install -y openjdk-17-jre-headless unzip \
        && TMP="$(mktemp -d)" \
        && curl -fsSL -o "$TMP/verapdf.zip" https://software.verapdf.org/rel/verapdf-installer.zip \
        && unzip -q "$TMP/verapdf.zip" -d "$TMP" \
        && sudo "$(ls -d "$TMP"/verapdf-greenfield-*)/verapdf-install" "$APP_DIR/deploy/verapdf-auto-install.xml"; then
        echo "veraPDF installed: $("$VERAPDF_DIR/verapdf" --version 2>/dev/null | head -1)"
    else
        echo "WARNING: veraPDF could not be installed; checks will run without it."
    fi
fi
# Web UI (frontend/): built with Node and served by nginx at http://<server-ip>/.
# It calls the API at /system on the same server, so no CORS setup is needed.
# Optional: if this step fails, the API and tester still deploy.
# Skip it with:  SKIP_UI=1 bash deploy/setup.sh
UI_DIR=/var/www/pdf-ui
if [ "${SKIP_UI:-0}" != "1" ]; then
    echo "==> Building the web UI into $UI_DIR"
    if ! command -v npm > /dev/null || [ "$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)" -lt 18 ]; then
        sudo apt-get install -y nodejs npm
    fi
    if (cd "$APP_DIR/frontend" && npm ci --no-audit --no-fund && VITE_API_URL=/system npm run build) \
        && sudo rm -rf "$UI_DIR" && sudo mkdir -p "$UI_DIR" \
        && sudo cp -r "$APP_DIR/frontend/dist/." "$UI_DIR/"; then
        echo "Web UI built."
    else
        echo "WARNING: the web UI could not be built; the API and tester still work."
    fi
fi

VERAPDF_ENV=""
if [ -x "$VERAPDF_DIR/verapdf" ]; then
    VERAPDF_ENV="Environment=VERAPDF_PATH=$VERAPDF_DIR/verapdf"
fi

# LLM settings (Phase 5). The API key lives only in this root-only file on the server,
# never in the repository. Created once with everything commented out (no key = the
# service uses its rule-based fallbacks); edit it, then: sudo systemctl restart pdf-system
LLM_ENV_FILE=/etc/pdf-system.env
if [ ! -f "$LLM_ENV_FILE" ]; then
    echo "==> Creating $LLM_ENV_FILE (add LLM_API_KEY there to enable AI suggestions)"
    sudo tee "$LLM_ENV_FILE" > /dev/null <<'ENVEOF'
# AI suggestions for the PDF accessibility system (see llm.py for every option).
# LLM_API_KEY=sk-or-...
# LLM_MODEL_TEXT=google/gemma-4-26b-a4b-it:free
# LLM_MODEL_VISION=google/gemma-4-26b-a4b-it:free
# LLM_FALLBACK_MODELS=nvidia/nemotron-3.5-super-vl:free
# LLM_DATA_COLLECTION=deny
# LLM_MAX_PER_DAY=50
# LLM_ENABLED=true
ENVEOF
    sudo chmod 600 "$LLM_ENV_FILE"
fi
sudo mkdir -p /var/cache/pdf-system
sudo chown "$APP_USER" /var/cache/pdf-system

# The deployed code version (release tag or commit), sent by the system as the
# X-Service-Version response header and logged at startup.
SERVICE_VERSION="$(git -C "$APP_DIR" describe --tags --always --dirty 2>/dev/null || echo unknown)"

echo "==> Creating services (version $SERVICE_VERSION)"
sudo tee /etc/systemd/system/pdf-system.service > /dev/null <<EOF
[Unit]
Description=PDF accessibility system (Team 1)
After=network.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR
$VERAPDF_ENV
EnvironmentFile=-$LLM_ENV_FILE
Environment=LLM_CACHE_DIR=/var/cache/pdf-system
Environment=SERVICE_VERSION=$SERVICE_VERSION
ExecStart=$VENV/bin/uvicorn main:app --host 127.0.0.1 --port 8001 --root-path /system --no-access-log
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/pdf-tester.service > /dev/null <<EOF
[Unit]
Description=PDF accessibility tester (Team 1)
After=network.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR/tester
ExecStart=$VENV/bin/uvicorn app:app --host 127.0.0.1 --port 8002 --root-path /tester --no-access-log
Restart=always

[Install]
WantedBy=multi-user.target
EOF

echo "==> Configuring nginx (/system, /tester and the web UI at /)"
# The hostname is remembered, so later re-runs (after code updates) keep HTTPS without
# passing DOMAIN again.
DOMAIN_FILE=/etc/pdf-system.domain
DOMAIN="${DOMAIN:-}"
if [ -z "$DOMAIN" ] && [ -f "$DOMAIN_FILE" ]; then
    DOMAIN="$(cat "$DOMAIN_FILE")"
fi
ACME_ROOT=/var/www/letsencrypt
sudo mkdir -p "$ACME_ROOT"

# Rate limits, per client IP, counted for POST requests only (GET pages are not limited).
sudo tee /etc/nginx/conf.d/pdf-accessibility-limits.conf > /dev/null <<'EOF'
map $request_method $pdf_post_client {
    POST    $binary_remote_addr;
    default "";
}
limit_req_zone  $pdf_post_client zone=pdf_process:10m rate=60r/m;
limit_req_zone  $pdf_post_client zone=pdf_testrun:10m rate=6r/m;
limit_conn_zone $pdf_post_client zone=pdf_conn:10m;
EOF

# Everything the site serves; included by the HTTP server and, with a certificate, by
# the HTTPS server, so both always serve the same thing.
sudo tee /etc/nginx/snippets/pdf-accessibility.conf > /dev/null <<'EOF'
client_max_body_size 100m;    # larger than 20 MB, so the app (not nginx) returns the JSON 413
proxy_read_timeout 2100s;     # worst-case tester run: 34 calls x 60 s + 10 s report = 2050 s
proxy_send_timeout 2100s;
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
limit_req_status 503;
limit_conn_status 503;

# Over the rate limit: the shared JSON error shape (openapi.yaml Error), not an HTML page.
# Only nginx's own 503s come here; a 503 from the app itself is passed through unchanged.
location @pdf_busy {
    default_type application/json;
    add_header Retry-After 30 always;
    return 503 '{"status":"error","error_code":"EXTERNAL_SERVICE_UNAVAILABLE","message":"Too many requests from this address (rate limit per client). Wait about 30 seconds and try again."}';
}

location = /system/process {
    limit_req zone=pdf_process burst=30 nodelay;
    limit_conn pdf_conn 2;
    error_page 503 = @pdf_busy;
    rewrite ^/system(/.*)$ $1 break;
    proxy_pass http://127.0.0.1:8001;
}
location = /tester/test/run {
    limit_req zone=pdf_testrun burst=3 nodelay;
    error_page 503 = @pdf_busy;
    rewrite ^/tester(/.*)$ $1 break;
    proxy_pass http://127.0.0.1:8002;
}
location /system/ {
    proxy_pass http://127.0.0.1:8001/;
}
location /tester/ {
    proxy_pass http://127.0.0.1:8002/;
}
location = /tester { return 301 /tester/; }

# Opening the bare /system address in a browser shows the web UI. Testers and
# graders only call paths below it (/system/health, /system/process, ...),
# which still go to the API above. API docs stay at /system/docs.
location = /system    { return 302 /system/ui/; }
location = /system/   { return 302 /system/ui/; }
location = /system/ui { return 301 /system/ui/; }
location ^~ /system/ui/ {
    alias /var/www/pdf-ui/;
    index index.html;
}

# Web UI: everything that is not /system or /tester.
root /var/www/pdf-ui;
location / {
    try_files $uri $uri/ /index.html;
}
location /assets/ {
    expires 7d;   # built file names change on every build, so caching is safe
}
EOF

write_site() {
    local cert="/etc/letsencrypt/live/$DOMAIN/fullchain.pem"
    {
        cat <<EOF
# Plain HTTP by IP address: testers, graders and registry URLs use this. Not redirected.
server {
    listen 80 default_server;
    server_name _;
    location ^~ /.well-known/acme-challenge/ { root $ACME_ROOT; }
    include snippets/pdf-accessibility.conf;
}
EOF
        if [ -n "$DOMAIN" ] && sudo test -f "$cert"; then
            cat <<EOF

# The hostname: browsers get HTTPS.
server {
    listen 80;
    server_name $DOMAIN;
    location ^~ /.well-known/acme-challenge/ { root $ACME_ROOT; }
    location / { return 301 https://\$host\$request_uri; }
}
server {
    listen 443 ssl;
    server_name $DOMAIN;
    ssl_certificate     /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    include snippets/pdf-accessibility.conf;
}
EOF
        fi
    } | sudo tee /etc/nginx/sites-available/pdf-accessibility > /dev/null
}

write_site
sudo ln -sf /etc/nginx/sites-available/pdf-accessibility /etc/nginx/sites-enabled/pdf-accessibility
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx

# HTTPS certificate (only with DOMAIN=...). Let's Encrypt checks the hostname through
# /.well-known/acme-challenge/ on port 80, which the HTTP server above already serves.
HTTPS_URL=""
if [ -n "$DOMAIN" ]; then
    echo "==> Getting a Let's Encrypt certificate for $DOMAIN"
    if [ -n "${CERTBOT_EMAIL:-}" ]; then   # optional: expiry warnings by email
        CONTACT=(--email "$CERTBOT_EMAIL")
    else
        CONTACT=(--register-unsafely-without-email)
    fi
    # Every failure below only prints a warning: the HTTP site keeps working.
    if ! sudo apt-get install -y certbot; then
        echo "WARNING: could not install certbot; HTTP keeps working, HTTPS is not set up."
    elif sudo certbot certonly --webroot -w "$ACME_ROOT" -d "$DOMAIN" --non-interactive \
            --agree-tos --keep-until-expiring --deploy-hook "systemctl reload nginx" \
            "${CONTACT[@]}"; then
        write_site
        if sudo nginx -t; then
            echo "$DOMAIN" | sudo tee "$DOMAIN_FILE" > /dev/null
            HTTPS_URL="https://$DOMAIN"
            echo "HTTPS enabled for $DOMAIN (renewed automatically by the certbot timer)."
        else
            echo "WARNING: the HTTPS nginx config failed its test; going back to HTTP only."
            DOMAIN=""
            write_site
            sudo nginx -t
        fi
    else
        echo "WARNING: no certificate for $DOMAIN. Check that the name points to this"
        echo "server and that ports 80 and 443 are open; HTTP keeps working meanwhile."
    fi
fi

echo "==> Starting everything"
sudo systemctl daemon-reload
sudo systemctl enable --now pdf-system pdf-tester
sudo systemctl restart pdf-system pdf-tester nginx
sleep 3

echo "==> Checking"
curl -fsS http://127.0.0.1/system/health && echo
curl -fsS -o /dev/null -w "tester docs: HTTP %{http_code}\n" http://127.0.0.1/tester/docs
curl -fsS -o /dev/null -w "web UI: HTTP %{http_code}\n" http://127.0.0.1/ || echo "web UI: not available"

IP="$(curl -fsS --max-time 3 https://checkip.amazonaws.com 2>/dev/null || echo '<server-ip>')"
cat <<EOF

Done. Deployed version:     $SERVICE_VERSION  (X-Service-Version header)
Web UI (for people):        http://$IP/system  (also http://$IP/)
${HTTPS_URL:+HTTPS:                      $HTTPS_URL/system  (web UI at $HTTPS_URL/)
}
Your registry URLs:
    System base URL: http://$IP/system
    Tester base URL: http://$IP/tester

Try in a browser:  http://$IP/system/docs   and   http://$IP/tester/docs
Logs if something breaks:  sudo journalctl -u pdf-system -n 50   (or pdf-tester)
EOF
