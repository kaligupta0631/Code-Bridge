# Showing CodeBridge online with GitHub Codespaces

A codespace is a Linux machine that GitHub runs for you. It runs the full server version ([deploy.md](deploy.md)):
accounts, private folders, the job queue, and a locked-down container for every build. It suits a demo or the viva.
It is not a permanent website, because it stops when nobody uses it.

**Cost:** nothing. A personal GitHub account gets 120 core-hours (60 hours on the 2-core machine) and 15 GB of storage a
month. Without a payment method on the account, GitHub blocks codespaces when that is used up; it does not charge. Do
not add a card. You can see what is left under GitHub **Settings > Billing and licensing**.

## Set it up once

1. Sign in to GitHub with the account that owns this repository.
2. Open **Settings > Codespaces** and set **Default idle timeout** to 240 minutes. Do this first: it only counts for
   codespaces made afterwards.
3. In the repository choose **Code > Codespaces > Create codespace on main**. If GitHub asks for a machine, take
   **2-core**.
4. Wait. The first start builds everything, so allow 20 minutes. The terminal then shows the address and the
   **sign-up code**. To follow the build, press `Ctrl+Shift+P` and choose **Codespaces: View Creation Log**.
5. Optional, our trained model: drag the folder `codebridge-codet5p-220m` from the laptop (`codebridge/models`) into
   `codebridge/models` in the codespace's file list. It is 450 MB. When the upload is finished run
   `bash codebridge/deploy/setup.sh`. Without the model, migrations use the rules only.
6. Check it: `bash codebridge/deploy/smoke_test.sh`. It must end with `All checks passed.`

## Before each demo

1. Open <https://github.com/codespaces> and start the codespace. CodeBridge starts by itself.
2. Open the **Ports** tab, right-click port 8080 and choose **Port Visibility > Public**. GitHub makes it private again
   at every restart, so this is needed each time.
3. Give your visitors the address and the sign-up code. To see them again: `bash codebridge/deploy/setup.sh show`.
4. Open the address yourself, in a private window. GitHub may show a notice about a shared port first; continue.

Visitors do not count as activity for GitHub. For a demo longer than the idle timeout, click or type something in the
codespace now and then. GitHub stops every codespace after 12 hours.

Afterwards choose **Stop codespace** on <https://github.com/codespaces>, so it does not use up your hours.

## Your data

Accounts, projects and jobs are in `/workspaces/.codebridge`. They stay when the codespace stops, restarts or is
rebuilt. They are **deleted with the codespace**, and GitHub deletes a codespace that was not used for 30 days. To keep a
copy, run `sudo bash codebridge/deploy/backup.sh /workspaces/backup` and download the file.

## What to know

- **Give the sign-up code only to people you know.** Uploaded code runs in containers without rights or internet, but a
  codespace also holds a GitHub key that can change this repository. With only the address, people get no further than
  the sign-in page.
- **One job runs at a time**, so a class shares the queue. Everyone can sign in and look at the same time.
- Everybody seems to come from one address, because GitHub hides the real ones. The limits for new accounts (100 a day)
  and wrong passwords (300 in 15 minutes) therefore count for all visitors together. Change them in
  `codebridge/deploy/.env`, then run `bash codebridge/deploy/setup.sh`.
- For the same reason CodeBridge cannot tell other websites by their address. It checks a token that only its own pages
  can read. A hostile codespace can at worst lock out a visitor who opens it, until they clear their cookies.
- To update: `git pull && bash codebridge/deploy/setup.sh`. The other everyday commands in [deploy.md](deploy.md) work
  too, in `codebridge/deploy`.
