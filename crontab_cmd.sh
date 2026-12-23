55 9,14,16,21 * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler.lock /workspace/Legal-Crawler/.venv/bin/python main.py >> logs/cron.log 2>&1
*/5 * * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler-moj.lock /workspace/Legal-Crawler/.venv/bin/python moj_watch.py >> logs/moj-watch.log 2>&1
*/5 * * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler-dates.lock /workspace/Legal-Crawler/.venv/bin/python date_watch.py >> logs/date-watch.log 2>&1
* * * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler-documents.lock /workspace/Legal-Crawler/.venv/bin/python document_watch.py >> logs/document-watch.log 2>&1
*/5 * * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler-ai.lock /workspace/Legal-Crawler/.venv/bin/python legal_ai.py >> logs/legal-ai.log 2>&1
*/5 * * * * cd /workspace/Legal-Crawler && mkdir -p logs && /usr/bin/flock -n /tmp/legal-crawler-weekly.lock /workspace/Legal-Crawler/.venv/bin/python weekly_digest.py --scheduled >> logs/weekly.log 2>&1
