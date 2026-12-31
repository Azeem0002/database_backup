# Object storage deployment — Tigris

The database backup service uses the S3 API, so Tigris replaces Backblaze B2 without an application-code change.

## Why Tigris

- Free tier: 5 GB standard storage per month, 10,000 Class A requests and 100,000 Class B requests.
- No payment card required to start on the free tier.
- No egress fees.
- S3-compatible API.

The free allowance is smaller than Cloudflare R2's 10 GB, but R2 requires a payment method to activate its subscription. Tigris is the better match for a no-card requirement.

Pricing: https://www.tigrisdata.com/pricing/

## Create storage

1. Open https://console.tigrisdata.com/ and create/sign in to an account.
2. Create a private bucket named `secure-login-database-backups`.
3. Open Access Keys and create a key named `database-backup-render`.
4. Grant that key read/write access only to the backup bucket.
5. Copy the access key ID and secret once. The ID starts with `tid_`; the secret starts with `tsec_`. Store them only in Render environment variables. Never commit them or paste them into chat.

## Render environment

Replace the Backblaze-specific object-store values with:

| Variable | Value |
|---|---|
| `S3_ENDPOINT_URL` | `https://t3.storage.dev` |
| `AWS_DEFAULT_REGION` | `auto` |
| `AWS_ACCESS_KEY_ID` | Tigris access key ID (`tid_...`) |
| `AWS_SECRET_ACCESS_KEY` | Tigris secret access key (`tsec_...`) |
| `BACKUP_S3_URI` | `s3://secure-login-database-backups/secure-login/` |
| `BACKUP_LIFECYCLE_MODE` | `external` |

Remove `AWS_REGION` if it still contains the old Backblaze region; if retained, it must also be `auto`. Keep all database, age-encryption, API-token, and scheduler variables unchanged.

Tigris uses region `auto` and endpoint `https://t3.storage.dev`. Use virtual-hosted addressing (the AWS CLI default); do not force path-style addressing.

## Retention

The service is configured with `BACKUP_LIFECYCLE_MODE=external`, which deliberately skips AWS lifecycle/versioning configuration calls. Keep this mode for Tigris unless the retention adapter is separately validated against Tigris. The backup API's daily/weekly/monthly retention policy remains application-managed; confirm expiry behavior in the Tigris console before treating retention as verified.

## Verify

After saving the Render variables and waiting for deployment/restart, trigger one manual backup and inspect its job result and Render logs. A successful run must complete upload and the subsequent `head-object` size/SHA-256 metadata verification. Do not count a queued job or a successful database dump alone as a successful remote backup.

Tigris S3 connection reference: https://www.tigrisdata.com/docs/
