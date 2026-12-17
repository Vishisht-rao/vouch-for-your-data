# Operator guide — running the provenance VM day to day

This is your cheat sheet for keeping the deployment healthy. First-time setup is in
[README.md](README.md); this file assumes it's already installed and running.

## Open a shell on the VM
- **GCP Console → Compute Engine → VM instances → click "SSH"** next to `provenance`. A terminal
  opens in a **new browser window** — no keys or setup needed.
- Or from your laptop: `gcloud compute ssh provenance --zone=<your-zone>`.

## You can close your laptop
The two witnesses and the tunnel run under **systemd on the VM**, completely independent of your SSH
session. Once installed they keep serving whether or not you're connected, and they come back on
their own after a VM reboot. **SSH is only for checking or fixing things — never for keeping it
alive.** So: start it, confirm it's up, close your laptop.

## Is it up?
```
systemctl is-active 'provenance-*' cloudflared      # want: all "active"
```
Or just open `https://llm.<domain>` in a browser. The three units are:
`provenance-llm`, `provenance-qualtrics-generate`, `cloudflared`.

## See what a service is doing
```
systemctl status provenance-llm          # current state + last few log lines
journalctl -u provenance-llm -f          # follow live logs  (-e jumps to the latest)
```
Swap `provenance-llm` for whichever unit you're inspecting.

## Something is down — fix it
- **One URL is down.** systemd already auto-restarts a crashed app (`Restart=always`). If it's still
  down, restart it and read the error:
  ```
  sudo systemctl restart provenance-<name>
  journalctl -u provenance-<name> -e
  ```
- **All URLs are down** (but SSH works). Usually the tunnel:
  ```
  sudo systemctl restart cloudflared
  journalctl -u cloudflared -e
  ```
- **Restart everything:**
  ```
  sudo systemctl restart 'provenance-*' cloudflared
  ```
- **The whole VM is stopped** (nothing responds, SSH fails). Start it again — services return
  automatically on boot, same URLs:
  ```
  gcloud compute instances start provenance --zone=<your-zone>
  ```
  (or the **Start** button in the Console).

## Update after you push new code
```
cd ~/vouch-for-your-data
git pull
sudo systemctl restart 'provenance-*'
```

## A batch was interrupted by a restart
In-flight batches are saved to disk every few seconds, so a restart loses at most the last few
seconds of finished items, which simply run again — the batch resumes. Because the API key is never written to disk, the CLI/UI may ask you (or the
researcher) to re-enter the OpenRouter API key to finish the remaining items. That's expected.

## The public URLs never change
The URLs belong to the Cloudflare **named tunnel**, not the machine. Restarting the apps, restarting
the tunnel, rebooting the VM, or even moving to a different VM keeps the same
`llm.<domain>` and `qualtrics.<domain>` addresses, so researchers never need a new link.
