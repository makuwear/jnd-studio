# Jewellery Design Catalog & Order App

Single-admin Flask + SQLite web application for managing jewellery designs, clients, orders, client-safe A4 PDFs (no CAD/STL info), and private CAD (STL) downloads.

## Local Development

```bash
python3 -m venv .venv
source .venv/bin/activate   # On Windows: .\.venv\Scripts\activate
pip install -r requirements.txt

export ADMIN_PASSWORD="your-strong-password"
export BUSINESS_NAME="Your Jewellery Studio"
export DATA_DIR="./data"
export HTTPS="0"

python app.py
```

Run tests:

```bash
pytest -v
```

## Ubuntu Production Deployment

1. **Install system packages**:
   ```bash
   sudo apt-get update
   sudo apt-get install -y python3-venv python3-pip sqlite3 caddy ufw
   ```

2. **Copy project to `/srv/catalog` and create virtualenv**:
   ```bash
   sudo mkdir -p /srv/catalog/data /srv/backups
   # Copy repo files to /srv/catalog
   cd /srv/catalog
   sudo python3 -m venv .venv
   sudo .venv/bin/pip install -r requirements.txt
   sudo chown -R www-data:www-data /srv/catalog
   ```

3. **Create `/etc/catalog.env` (mode `600`, owned by `root:www-data`)**:
   ```env
   ADMIN_PASSWORD=<YOUR_STRONG_PASSWORD>
   BUSINESS_NAME=Your Jewellery Studio
   DATA_DIR=/srv/catalog/data
   HTTPS=1
   ```
   ```bash
   sudo chmod 640 /etc/catalog.env
   sudo chown root:www-data /etc/catalog.env
   ```

4. **Enable systemd service**:
   ```bash
   sudo cp /srv/catalog/deploy/catalog.service /etc/systemd/system/catalog.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now catalog
   ```

5. **Configure Caddy**:
   Replace `YOUR_DOMAIN` in `/srv/catalog/deploy/Caddyfile` with your domain, copy to `/etc/caddy/Caddyfile`, and reload:
   ```bash
   sudo cp /srv/catalog/deploy/Caddyfile /etc/caddy/Caddyfile
   sudo systemctl reload caddy
   ```

6. **Enable UFW firewall**:
   ```bash
   sudo ufw allow 22/tcp
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw --force enable
   ```

7. **Daily backup cron (keeps last 14 backups in `/srv/backups`)**:
   ```bash
   sudo chmod +x /srv/catalog/deploy/backup.sh
   echo "0 2 * * * root /srv/catalog/deploy/backup.sh" | sudo tee /etc/cron.d/catalog-backup
   ```

## Restoring a Backup

```bash
sudo systemctl stop catalog
sudo tar -xzf /srv/backups/catalog_backup_YYYYMMDD_HHMMSS.tar.gz -C /srv/catalog/data
sudo chown -R www-data:www-data /srv/catalog/data
sudo systemctl start catalog
```

## Updating the Site

```bash
# Copy updated files into /srv/catalog
cd /srv/catalog
sudo .venv/bin/pip install -r requirements.txt
sudo chown -R www-data:www-data /srv/catalog
sudo systemctl restart catalog
```
