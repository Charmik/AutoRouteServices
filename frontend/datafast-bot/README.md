# DataFast bot traffic tracking

The dashboard's "Bot traffic" card (AI answers / Indexing / Training) needs server-side reports: crawlers
fetch raw HTML and never run the browser script. routecycle.com is static files behind nginx, so instead of
DataFast's Node package, `datafast_bot_tracker.py` follows `/var/log/nginx/access.log` on the DO box
(46.101.222.169) and POSTs crawler page requests to `https://datafa.st/api/ai-crawls`
([docs](https://datafa.st/docs/bot-traffic-tracking)). nginx config is unchanged.

What gets sent: GET/HEAD, user agent matching a crawler hint, not `/api`, `/reverse`, `/assets` or static
files (robots.txt, llms.txt, sitemap*.xml and .md stay in), not 3xx redirects. Query strings are dropped.
Fields: website id, domain, URL, user agent, client IP, status. DataFast classifies and IP-verifies.

## Install / update

```bash
scp AutoRouteServices/frontend/datafast-bot/datafast_bot_tracker.py root@46.101.222.169:/opt/datafast-bot/
scp AutoRouteServices/frontend/datafast-bot/datafast-bot.service root@46.101.222.169:/etc/systemd/system/
ssh root@46.101.222.169 'systemctl daemon-reload && systemctl enable --now datafast-bot && systemctl status datafast-bot --no-pager'
```

(first time: `ssh root@46.101.222.169 mkdir -p /opt/datafast-bot`)

Check: `ssh root@46.101.222.169 journalctl -u datafast-bot -n 50` (hourly `sent=/failed=` line), and
`python3 /opt/datafast-bot/datafast_bot_tracker.py --dry-run --from-start` to see what would be sent.
