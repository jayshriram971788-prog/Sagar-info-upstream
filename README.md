<div align="center">

# 🚀 FREE FIRE INFO API

<img src="https://readme-typing-svg.demolab.com?font=Orbitron&weight=700&size=25&duration=2800&pause=900&color=00E5FF&center=true&vCenter=true&width=700&lines=FREE+FIRE+PLAYER+INFO+API;FAST+%E2%80%A2+SIMPLE+%E2%80%A2+POWERFUL;BUILT+FOR+API+%26+BOT+PROJECTS" alt="Typing Animation">

<br>

<img src="https://img.shields.io/badge/STATUS-ONLINE-00C853?style=for-the-badge&logo=statuspage&logoColor=white">
<img src="https://img.shields.io/badge/PYTHON-3.x-3776AB?style=for-the-badge&logo=python&logoColor=white">
<img src="https://img.shields.io/badge/FLASK-API-000000?style=for-the-badge&logo=flask&logoColor=white">
<img src="https://img.shields.io/badge/VERCEL-READY-000000?style=for-the-badge&logo=vercel&logoColor=white">

<br><br>

**A clean and lightweight Free Fire information API for player data, statistics and account search.**

</div>

---

## ✨ Features

<div align="center">

| ⚡ Feature | 📌 Description |
|:---:|:---|
| 👤 **Account Info** | Fetch detailed player information |
| 📊 **Player Stats** | Get player statistics |
| 🔎 **Player Search** | Search players by name |
| 🌍 **Multi-Server** | Supports multiple Free Fire regions |
| 🚀 **Fast API** | Lightweight Flask-based endpoints |
| ☁️ **Vercel Ready** | Easy serverless deployment |
| 🛡️ **JSON Response** | Clean API-friendly responses |
| 🔧 **Easy Config** | Simple project configuration |

</div>

---

## 🌐 API Endpoints

### 👤 Account Information

```http
GET /accinfo?uid=PLAYER_UID&server=IND
```

### 📊 Player Statistics

```http
GET /stats?uid=PLAYER_UID&server=IND
```

### 🔎 Player Search

```http
GET /search?keyword=PLAYER_NAME&server=IND
```

---

## 🌍 Supported Servers

<div align="center">

| 🌎 Server | 🌎 Server | 🌎 Server |
|:---:|:---:|:---:|
| 🇮🇳 IND | 🇸🇬 SG | 🇮🇩 ID |
| 🇲🇾 ME | 🇻🇳 VN | 🇹🇭 TH |
| 🌐 CIS | 🇧🇩 BD | 🇵🇰 PK |
| 🇪🇺 EU | 🇹🇼 TW | 🇧🇷 BR |
| 🇺🇸 NA | | |

</div>

---

## 🔄 API Flow

```text
                 ┌───────────────────┐
                 │      CLIENT       │
                 │   Bot / Website   │
                 └─────────┬─────────┘
                           │
                           ▼
                 ┌───────────────────┐
                 │    FLASK API      │
                 │ /accinfo /stats   │
                 │     /search       │
                 └─────────┬─────────┘
                           │
                           ▼
                 ┌───────────────────┐
                 │   GAME SERVICES   │
                 │   Player Data     │
                 └─────────┬─────────┘
                           │
                           ▼
                 ┌───────────────────┐
                 │   JSON RESPONSE   │
                 └───────────────────┘
```

---

## 📁 Project Structure

```text
FREE-FIRE-INFO-API/
│
├── 📂 Api/
│   ├── Account.py
│   ├── InGame.py
│   └── ...
│
├── 📂 Configuration/
│   └── APIConfiguration.py
│
├── 📂 Protobuf/
│   └── ...
│
├── 📄 app.py
├── 📄 requirements.txt
├── 📄 vercel.json
└── 📄 README.md
```

---

## ⚙️ Configuration

Project configuration is handled through:

```text
Configuration/APIConfiguration.py
```

Make sure the required configuration values are available before deployment.

---

## 🧪 Example Requests

### Account Info

```bash
curl "https://YOUR-DOMAIN.vercel.app/accinfo?uid=PLAYER_UID&server=IND"
```

### Stats

```bash
curl "https://YOUR-DOMAIN.vercel.app/stats?uid=PLAYER_UID&server=IND"
```

### Search

```bash
curl "https://YOUR-DOMAIN.vercel.app/search?keyword=PLAYER_NAME&server=IND"
```

---

## 📦 Installation

```bash
git clone YOUR_REPOSITORY_URL
cd FREE-FIRE-INFO-API

pip install -r requirements.txt
```

Run locally:

```bash
python app.py
```

The API will be available at:

```text
http://127.0.0.1:5000
```

---

## ☁️ Vercel Deployment

### 1️⃣ Install Vercel CLI

```bash
npm install -g vercel
```

### 2️⃣ Login

```bash
vercel login
```

### 3️⃣ Deploy

```bash
vercel
```

### 4️⃣ Production Deploy

```bash
vercel --prod
```

After deployment, use your Vercel domain with the API endpoints shown above.

---

## 📋 Response Format

The API returns JSON responses suitable for:

- 🤖 Telegram bots
- 🌐 Websites
- 📱 Mobile applications
- 🧩 Discord bots
- 🔧 Automation tools
- 📊 Dashboard projects

Example:

```json
{
  "success": true,
  "data": {}
}
```

---

## 🛠️ Tech Stack

<div align="center">

<img src="https://skillicons.dev/icons?i=python,flask,vercel,git,github&theme=dark" alt="Tech Stack">

</div>

---

## 📌 Notes

- Use a valid Free Fire UID when calling player endpoints.
- Use the correct server code for the target account.
- Search requests should contain a meaningful player name.
- Keep API configuration values private.
- Do not expose private credentials or sensitive configuration in public repositories.

---

## ❤️ Credits

<div align="center">

### ⚡ FREE FIRE INFO API

**Built for fast and simple Free Fire player-data integrations.**

<br>

<img src="https://capsule-render.vercel.app/api?type=waving&color=00E5FF&height=120&section=footer">

</div>


## Updated account-info parameters

`GET /accinfo?uid=<uid>` supports:

- `server` (optional) — explicit region. If omitted, IND is tried first, then the remaining regions in batches of two.
- `need_gallery_info` (default `false`)
- `call_sign_src` (default `7`)
- `need_spark_info` (default `false`)
- `need_blacklist` (default `true`)

Example:

```text
/accinfo?uid=1205209325&need_gallery_info=true&call_sign_src=7&need_spark_info=true&need_blacklist=true
```

The API uses bounded region concurrency (two regions at a time after IND). A received HTTP 429 is persisted as a five-day cooldown for that region and endpoint in `Configuration/rate_limits.json`. Cooldowns are endpoint-specific: an `/accinfo` cooldown does not automatically disable `/search` or `/stats`. The app does not switch guest identities after a 429. Token-provider failures and invalid authorization are handled separately.

For production, run behind a WSGI server (for example, Waitress or Gunicorn where supported); do not expose Flask's development server.
