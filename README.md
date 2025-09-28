GitLab Backup Script

Back up all GitLab projects you can access, or all projects under a specified group, by creating/refreshing local bare mirror clones for each project.

Requirements
- Python 3.8+
- git CLI in PATH
- requests Python package

Install
- Optional virtualenv recommended
- pip install -r requirements.txt

Usage
Backup every project you have membership for:
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN --backup-dir ./backups

Backup all projects under a specific group by full path:
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN --group-path my-org/platform --backup-dir ./backups

Backup by group ID, include archived, run 6 jobs:
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN --group-id 1234 --include-archived --jobs 6 --backup-dir ./backups

Notes
- Uses mirror clones (git clone --mirror). Re-runs will update mirrors with git remote update --prune.
- The token is embedded into the HTTPS URL as oauth2:<token> so private repos can be cloned. Avoid sharing console logs.
- Required token scopes: read_api and read_repository.
- Use --dry-run to list targeted projects without cloning.
- Use --json to print a machine-readable summary at the end.
