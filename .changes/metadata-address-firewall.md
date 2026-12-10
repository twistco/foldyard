---
section: Security
bump: patch
---

- **On a cloud machine, turn on `[machine] firewall`: without it, a container in the VM reaches the
  machine's metadata service.** The VM's network makes every connection from your computer's side,
  so a direct request to `169.254.169.254` gets what your computer would get there, which on AWS,
  GCP or Azure is the machine's own credentials. The proxy refuses the address, but software that
  ignores the proxy never meets it; the VM firewall refuses it outright. docs/gcp.md said the
  address led nowhere in the VM; docs/networking.md now says when it doesn't. A new host-tier test
  (`tests/test_cloud_metadata_e2e.py`) proves both cases on every e2e run, on Linux and WSL2.
