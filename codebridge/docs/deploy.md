# Running CodeBridge for several users

This puts CodeBridge on one Linux server, reachable at `https://<your domain>`. For one person on a laptop, use
`streamlit run app.py` as before; nothing below is needed. For a demo without a server, use
[GitHub Codespaces](codespaces.md): free, no card, but not always on.

```
browser --https--> caddy --> web --queue on disk--> worker --> one locked-down container per build or test
                                                                 \--> maven-mirror --> Maven Central
```

## 1. Get a server

One virtual machine with **8 GB of memory, 2 or more CPUs, 40 GB of disk**, Ubuntu 24.04, and a public IP address.
Intel/AMD and ARM both work. Website hosts such as Streamlit Community Cloud, Hugging Face Spaces, Vercel or Render
do not: CodeBridge has to start containers for the uploaded projects, and those hosts do not allow it.

Without paying or giving a card: Azure for Students (needs a college e-mail; $100 of credit, and the server stops when
it is used up). Choose Ubuntu 24.04 and a size with 2 CPUs and 8 GB, check the price shown there, and press **Stop** in
the portal between demos so the credit lasts longer.

In the provider's firewall open TCP ports **80** and **443** to everyone, and **22** (SSH) only to yourself if you can.

Then install Docker 28 or newer on it: <https://docs.docker.com/engine/install/ubuntu/>

## 2. Choose the address

With a domain of your own, add an `A` record that points to the server's IP address. Without one, give `setup.sh` the
IP address and it uses `<ip>.sslip.io`, a free public name service. Your own domain is more reliable.

## 3. Install

```bash
git clone https://github.com/kaligupta0631/Code-Bridge.git
cd Code-Bridge/codebridge/deploy
./setup.sh codebridge.example.com      # or: ./setup.sh 203.0.113.7
```

It writes the settings to `.env`, builds the images (3 minutes on GitHub's machines, longer on a small server), starts everything and prints the
address and the **sign-up code**. Give both to your users; without the code nobody can create an account.

## 4. Copy the trained model (optional)

The model is not in git. Run `python training/compact_model.py` once first (the 8-bit copy halves the memory the
worker needs). From the laptop, in the `codebridge` folder:

```bash
scp -r models/codebridge-codet5p-220m user@server:Code-Bridge/codebridge/models/
```

Then run `./setup.sh` on the server again. Without the model, migrations use the rules only.

## 5. Check it

```bash
./smoke_test.sh
```

It signs up two test users, runs a build that tries to break out, migrates a project while the worker gets killed,
restarts everything, and deletes the test users. It takes about 3 minutes on GitHub's machines. The same check runs on GitHub (`.github/workflows/deploy-test.yml`).

## How it meets the requirements

| Requirement | How |
|---|---|
| Several users | Accounts with a user name and password. Jobs go through a queue that takes turns between users. |
| Data survives a restart | Accounts, projects, jobs and gates are in `/srv/codebridge` on the server's disk. A job that a restart interrupts goes on from its last saved step. |
| No secrets in the frontend | The app has no API keys. Passwords and session tokens are stored only as hashes, the session cookie cannot be read by scripts or used by other websites, and the browser never gets the sign-up code, server paths or error traces. |
| Uploaded code is safe | Each user has a private folder that only the app's own system user can open. Archives are checked (paths, links, size, number of files), and only source and text files are kept. |
| Isolated execution | Uploaded code is only built and run in a new container per step: not root, no rights, no internet, a read-only copy of that one project, limits on memory, CPU, processes and time. |
| Frontend talks to backend | The page (`web`) and the backend (`worker`) share a queue in the data folder. The browser uses one HTTPS address. |
| No localhost | The address comes from `CODEBRIDGE_DOMAIN`. Containers find each other by name. |
| No excessive use | There is no paid AI API to run up a bill. What costs is our own model and the builds, so migrations, uploads, storage, queue length and time per step are limited, per user and for the server. |

## Everyday tasks

All in `codebridge/deploy` on the server.

| Task | Command |
|---|---|
| Update | `git pull && ./setup.sh` |
| Change a setting or limit | edit `.env`, then `./setup.sh` |
| Stop new sign-ups | change `CODEBRIDGE_SIGNUP_CODE` in `.env`, then `./setup.sh` |
| List users | `docker compose exec web python -m codebridge.server.admin users` |
| New password for a user | `docker compose exec web python -m codebridge.server.admin password NAME` |
| Block or delete a user | `docker compose exec web python -m codebridge.server.admin disable NAME` (or `enable`, `delete`) |
| See what happens | `docker compose logs -f web worker`; one step: `/srv/codebridge/logs/task-<number>.log` |
| Back up | `sudo ./backup.sh` (add it to cron, and copy the files off the server) |
| Free disk space | `docker builder prune` |

Restore a backup: `docker compose down`, empty `/srv/codebridge`, `sudo tar -xzpf <file> -C /srv/codebridge`,
`docker compose up -d`.

## What to know before you share the address

- **Containers are strong, not perfect.** They share the server's Linux kernel. Keep the server updated, use it only for
  CodeBridge, and give the sign-up code to people you know.
- **The worker can control Docker**, which is as good as root on the server. It is not reachable from the internet and
  never runs uploaded code itself.
- **You, the owner, can read users' projects** on the disk and in backups. Tell your users, and ask them to remove
  passwords and keys before they upload.
- **Names of libraries leave the server.** The security scan asks osv.dev about the libraries in a project's `pom.xml`,
  and builds download them from Maven Central. The code itself is not sent anywhere.
- **Builds only get libraries from Maven Central.** A project that needs a private repository is migrated, but its
  build and tests fail.
- **A hostile build can use disk space** until its step ends. The worker stops a step when less than 2 GB is free.
- **There is no password reset by e-mail.** The owner sets a new password with the command above.
- One job runs at a time on 8 GB. With 16 GB set `CODEBRIDGE_WORKERS=2`.
