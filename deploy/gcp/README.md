# Hosting VOUCH on a Google Cloud VM

This hosts both witnesses on one Google Compute Engine VM, behind stable public HTTPS URLs, using
a Cloudflare tunnel. systemd keeps everything running across crashes and reboots, so once it's set
up you can close your laptop.

| Witness | Public URL | Local port |
|---|---|---|
| VOUCH for LLM Evaluations (website, and the server for `cli.py` and the agent skill) | `https://llm.<domain>` | 8000 |
| VOUCH for Survey Data (the site where researchers download their signed dataset) | `https://qualtrics.<domain>` | 8056 |

The apps bind to **127.0.0.1 only** — nothing is exposed on the VM's network. The Cloudflare tunnel
is the sole entrance, and it connects **outbound**, so the VM needs **no inbound web ports** (SSH only).

> Day-to-day operation (checking status, restarts, crash recovery) is in **[OPERATOR.md](OPERATOR.md)**.
> This file is the one-time setup.

---

## 1. Get a domain onto Cloudflare (one-time)
Stable subdomains require a domain managed by Cloudflare (free account):
- Register one via **Cloudflare Registrar** (~$10/yr), **or**
- Add a domain you/your advisor already control (move its DNS to Cloudflare).

## 2. Create the VM
**Console:** Compute Engine → **VM instances → Create instance** →
- Name `provenance`; pick a Region/Zone (e.g. `us-central1-a`)
- **Machine configuration → E2 → `e2-small`** (2 vCPU, 2 GB)
- **Boot disk → Change → Debian 12**, 20 GB
- **Leave "Allow HTTP/HTTPS traffic" UNCHECKED** (the tunnel is outbound-only)
- **Create**, then click **SSH**.

**Or `gcloud`:**
```
gcloud compute instances create provenance \
  --zone=us-central1-a \
  --machine-type=e2-small \
  --image-family=debian-12 --image-project=debian-cloud \
  --boot-disk-size=20GB
gcloud compute ssh provenance --zone=us-central1-a
```

**Sizing:** `e2-small` (2 GB, ~$12/mo) is enough — the apps peak ~250 MB. Bump to `e2-medium` (4 GB)
only if several participants run big batches at once. Just change `--machine-type`; nothing else
changes. Keep it **x86-64** (`debian-12`) — the E2 family is x86-only and all deps run cleanly there.

## 3. Clone the repo (on the VM)
```
git clone https://github.com/Vishisht-rao/vouch-for-your-data.git
cd vouch-for-your-data
```

## 4. Install dependencies
```
bash deploy/gcp/setup.sh
```
This creates a Python venv at `~/provenance-venv` with both witnesses' dependencies and installs
`cloudflared`. Safe to re-run.

## 4b. Make your own signing keys (on the VM)
The repo has only the public keys of the hosted service. Your deployment needs its own key
pair, made on the VM so the private keys never leave it:
```
cd ~/vouch-for-your-data/llm_witness && ~/provenance-venv/bin/python key_generator.py
cd ~/vouch-for-your-data/survey_witness && ~/provenance-venv/bin/python key_generator.py
```
This writes `witness_sk.mldsa87` (private, gitignored) and `witness_pk.mldsa87` (public) in
each folder. Publish the two public keys so verifiers can check your receipts.

## 4c. Set up the email inbox
The Qualtrics witness reads survey responses from a Gmail inbox, and both witnesses send
one-time verification codes from it. Make a Gmail account for this, then:
- In Google Cloud, enable the Gmail API, create an OAuth client of type "Desktop app", and
  download its JSON as `survey_witness/credentials.json` on your laptop (gitignored).
- Set `PROVENANCE_INBOX` to the inbox address in `provenance-llm.service` and
  `provenance-qualtrics-generate.service` (the default is the hosted service's address).
- Make the Gmail login as described under "Qualtrics collection" below.

## 5. Authorize the tunnel and write the config
`cloudflared tunnel login` prints a URL — open it in your **laptop** browser and pick your domain.
```
cloudflared tunnel login
cloudflared tunnel create provenance          # prints the tunnel UUID and writes the creds .json
for h in llm qualtrics; do
  cloudflared tunnel route dns provenance "$h.<domain>"
done
```
Then create the tunnel config from the template:
```
cp deploy/gcp/cloudflared/config.example.yml deploy/gcp/cloudflared/config.yml
nano deploy/gcp/cloudflared/config.yml     # fill in <TUNNEL_UUID>, the creds path, and <domain>
```
`config.yml` is gitignored — it lives only on the VM. The credentials `.json` stays in
`~/.cloudflared/` and is never committed.

## 6. Install and start the services
```
bash deploy/gcp/install-services.sh
```
This fills the systemd unit templates in with this machine's user/paths, installs them to
`/etc/systemd/system/`, and starts all three units (the two witnesses and the tunnel). They now run in the
background and restart on crash or reboot.

## 7. Verify
```
systemctl is-active 'provenance-*' cloudflared     # all should print "active"
curl -sI localhost:8000 localhost:8056   # each responds
```
Then open the two public URLs in a browser. Point the CLI at the logger:
```
export PROVENANCE_SERVER=https://llm.<domain>      # was http://localhost:8000
```

---

## Updating after you push new code
```
cd ~/vouch-for-your-data
git pull
sudo systemctl restart 'provenance-*'
```
If you changed the tunnel hostnames/config, also `sudo systemctl restart cloudflared`.

## LLM logger accounts
Every Researcher ID has a password and a recovery email, and the logger only shows a researcher
their own runs. Accounts live in `llm_witness/logs/.accounts/` (only salted password
hashes, never passwords). Sign-up and password-reset verification codes are emailed with the same Gmail login
the Qualtrics collector uses (`PROVENANCE_GMAIL_TOKEN`, set in `provenance-llm.service`). To let
someone back in by hand, delete their `<id>.json` there; the ID can then be registered again and
keeps its runs.

## Qualtrics collection
The VM collects survey responses from the logging inbox itself. A timer
(`provenance-qualtrics-collect.timer`) saves every waiting response every 5 minutes, because
Qualtrics stops serving a response's report link after a while. Clicking Generate Files
collects anything still waiting for that survey and signs again if something changed.
Datasets live in `~/provenance-data/qualtrics/` and the Gmail login in
`~/provenance-data/gmail_token.json`, both outside the repo so `git pull` never touches them.
They are the only copy, so back up `~/provenance-data/`.

The Gmail login has to be made on a laptop (it needs a browser) and copied over:
```
# laptop, in survey_witness/: log in as your inbox account when the browser opens
rm -f token.json && ../venv/bin/python -c "import pipeline; pipeline.get_service()"
cat token.json        # copy the whole line it prints

# VM: paste it in, then save (Ctrl+O, Enter) and exit (Ctrl+X)
nano ~/provenance-data/gmail_token.json
chmod 600 ~/provenance-data/gmail_token.json
```
If the Google Cloud app behind `credentials.json` is in "Testing" mode, Google ends this login
after 7 days and collection stops. Publish the app ("In production") so it lasts.

Downloads need a one-time verification code, emailed to the Reply-To in the survey's Qualtrics workflow.
Each survey is locked to the Qualtrics account its first email came from (`<sid>_owner.json`),
and emails claiming that survey from another account are refused and logged. Surveys collected
before owners existed get theirs once from the inbox:
```
cd ~/vouch-for-your-data/survey_witness
PROVENANCE_QUALTRICS_DATA=~/provenance-data/qualtrics PROVENANCE_GMAIL_TOKEN=~/provenance-data/gmail_token.json \
  ~/provenance-venv/bin/python pipeline.py backfill-owners
```
To hand a survey to a different owner, edit or delete its `_owner.json` (deleting it lets the
next email set the owner).

Check on it:
```
systemctl list-timers provenance-qualtrics-collect      # when it last ran and runs next
journalctl -u provenance-qualtrics-collect -n 30        # what the last runs collected
```
