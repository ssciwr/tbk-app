# Documentation for system administrators

## Hardware Requirements

Currently these are the requirements for running the application.
* A rather small virtual machine
	* 2 vCPUs should be enough
	* 8 GB RAM should be enough
* Needs to be accessible from both the network where the hospital is operating and from the backend
* Access to a persistently available, supported Storage backend. This is currently limited to a Seafile instance (in Heidelberg: [HeiBox](https://heibox.uni-heidelberg.de))
* An NVidia GPU with ~40GB VRAM on some machine - not directly on above VM!

If you do not have 40GB of VRAM, there is possibilities to trim this down, but they might require work on the code or might affect generation results. Please get in touch if you need this.

## Virtual machine Setup

We recommend a setup with `docker`, which reduces the software requirements on the VM to a minimum. First, get the code:

```bash
git clone https://github.com/ssciwr/tbk-app.git
cd tbk-app
```

Then, copy and adapt the configuration files to your needs:
```bash
mv .env.example .env
mv ./backend/.env.example ./backend/.env
```

Then, start the service:
```bash
docker compose -f compose.prod.yaml up -d --build
```

Optionally, you can register this as a system.d service by adjusting [teddy-app.service](teddy-app.service) and placing it in `/etc/systemd/system/teddy-app.service`. Then, run:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now teddy-app.service
sudo systemctl status teddy-app.service
```

## Direct Runway generation

Image generation is performed by the backend in an in-process background service. No GPU host,
runner installation, runner password, or separate worker process is required. The backend first
uses Mistral to analyse the plush image and write the prompt, then submits a reference-guided
text-to-image request to Runway and stores the results in the normal review queue.

Add these values to `backend/.env`:

```env
MISTRAL_API_KEY="YOUR_MISTRAL_API_KEY"
MISTRAL_MODEL="ministral-14b-latest"
RUNWAY_API_KEY="YOUR_RUNWAY_API_KEY"
RUNWAY_MODEL="seedream5.5"
RUNWAY_API_URL="https://api.dev.runwayml.com/v1"
RUNWAY_TASK_TIMEOUT_SECONDS=600
RUNWAY_POLL_SECONDS=1
```

The backend needs outbound HTTPS access to both the MistralAI and Runway APIs. Start the normal
backend/frontend deployment; generation starts automatically when a case image is uploaded.

### MistralAI VLM Access

Due to the the high VRAM demands, we have decided to move away from on-premise VLMs, but
use the MistralAI API instead. The choice of MistralAI was made because its models showed very
good capabilities to reason about anatomy (e.g. compared to chinese models). The used model
currently (April 2026) costs 0.17EUR/1M tokens which is enough for >500 input images.

The MistralAI setup as of April 2026 is:
* Subscribe to the "Scaling Plan" for Mistral AI Studio. No subscription cost, but credit card details required.
* Create an API key at https://admin.mistral.ai/organization/api-keys
* Supply this API key via `MISTRAL_API_KEY` in `backend/.env`.

Runway API keys and model availability are managed through the Runway account used by the
deployment. The backend uses reference-guided text-to-image generation at `1024:1024`; the
Mistral prompt stage also explicitly suppresses labels, writing, watermarks, and annotations.

## Storage Configuration

An important design idea of the application was that the application setup is only required during the teddy bear hospital itself, but images are stored persistently elsewhere. The QR codes handed out to the children directly resolve to these storage URLs without requiring the backend.

Currently, only two storage backends are implemented:
* [Seafile](https://www.seafile.com/en/home/)
* Local filesystem storage (intended for debugging)

Additional storage backends (e.g. NextCloud, S3 Buckets etc.) are possible, but would require somebody capable and willing to implement them.

### Setup of the Seafile backend

You need to configure `backend/.env` to point to the correct SeaFile instance. The following two libraries are needed:

* `SEAFILE_URL`
* `SEAFILE_LIBRARY_NAME`

Additionally you need to provide one of the following:

* `SEAFILE_REPO_TOKEN` (preferred if your Seafile API runs version >= 12): This can be generated directly in the UI library settings.
* `SEAFILE_ACCOUNT_TOKEN` (preferred for Seafile API version 11): This can be generated directly in the UI account settings ("Web API Auth Token")
* `SEAFILE_USERNAME`/`SEAFILE_PASSWORD`: Discouraged due to potential leaking of credentials.
