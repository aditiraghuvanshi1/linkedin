Recruiter Outreach Pipeline (API C2C)

Finds recent US IT-recruiter posts, extracts publicly posted contact details, and sends templated emails. Everything is logged to SQLite.

Pipeline
Search: keyword combinations (Java Developer C2C / Bench / Hotlist / W2 / Full-Time) through a pluggable PostSource.
Filter: posts from the last 24 hours only (future-dated posts rejected) and US-based only.
Extract: recruiter name, company, profile URL, keyword, posted date, and the email address written publicly in the post. No email in the post means the post is skipped.
Send: company template over SMTP, with delays between sends and a per-run cap.
Log: contacts and email_log tables (sent, failed, dry_run) plus a suppression list.
Setup
bash
pip install -r requirements.txt
cp .env.example .env      # then fill in values
Run
bash
# Safe test with sample data (DRY_RUN is true by default, nothing is sent)
python recruiter_outreach.py --source json --file posts_sample.json

# With the company's approved API (needs API_BASE_URL and API_KEY)
python recruiter_outreach.py --source api

# Real sending (only after the template and SMTP are approved)
DRY_RUN=false python recruiter_outreach.py --source api
Safeguards
Dry run by default; dry-run records never block a later real send.
Each address is emailed once; addresses in suppression are never emailed.
Rate limiting: 20 to 45 seconds between sends, MAX_EMAILS_PER_RUN cap.
Every email carries an opt-out line (add the company's postal address to the template for CAN-SPAM).
Credentials come from environment variables only.
Pending (needs company input)
Approved API URL and credentials / data provider integration (ApprovedApiSource)
Approved email template
SMTP configuration and sender domain
Approved method for LinkedIn access: automated login and scraping are NOT implemented because they violate LinkedIn's User Agreement.
Files
recruiter_outreach.py: the pipeline
posts_sample.json: test data covering valid, old, future-dated, non-US, no-email and duplicate posts
.env.example: configuration template
