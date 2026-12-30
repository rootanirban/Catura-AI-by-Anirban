<div align="center">

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:6366f1,50:8b5cf6,100:10b981&height=220&section=header&text=Catura%20AI&fontSize=72&fontColor=ffffff&animation=fadeIn&fontAlignY=38&desc=One%20workspace.%20Many%20models.%20Real%20work.&descAlignY=60&descSize=18" width="100%" alt="Catura AI banner" />

<a href="https://catura.duckdns.org/">
  <img src="static/icons/catura-ai-official.png" width="110" alt="Catura AI logo" />
</a>

<br/>

<a href="https://catura.duckdns.org/">
  <img src="https://readme-typing-svg.demolab.com?font=Inter&weight=600&size=22&duration=2500&pause=900&color=8B5CF6&center=true&vCenter=true&width=700&lines=Chat+with+multiple+AI+models;Search+the+web+in+real+time;Keep+your+context+with+memory;Generate+and+format+code" alt="Chat, search, remember, code" />
</a>

<br/><br/>

[![Live Demo](https://img.shields.io/badge/🚀_Try_Catura_AI-Live_Demo-6366f1?style=for-the-badge)](https://catura.duckdns.org/)
[![Star](https://img.shields.io/badge/⭐_Star-This_Repo-f59e0b?style=for-the-badge)](https://github.com/Anidas-crypto/Catura-AI-by-Anirban/stargazers)

![Stars](https://img.shields.io/github/stars/Anidas-crypto/Catura-AI-by-Anirban?style=flat-square&color=6366f1)
![Forks](https://img.shields.io/github/forks/Anidas-crypto/Catura-AI-by-Anirban?style=flat-square&color=8b5cf6)
![Issues](https://img.shields.io/github/issues/Anidas-crypto/Catura-AI-by-Anirban?style=flat-square&color=10b981)
![Last Commit](https://img.shields.io/github/last-commit/Anidas-crypto/Catura-AI-by-Anirban?style=flat-square&color=0ea5e9)
![License](https://img.shields.io/badge/License-Apache_2.0-f59e0b?style=flat-square)
![Visitors](https://komarev.com/ghpvc/?username=Anidas-crypto-Catura-AI&label=Visitors&color=8b5cf6&style=flat-square)

<br/>

**[✨ Features](#features)** &nbsp;•&nbsp;
**[🤖 Models](#models)** &nbsp;•&nbsp;
**[🏗️ Architecture](#architecture)** &nbsp;•&nbsp;
**[⚙️ Quick Start](#quick-start)** &nbsp;•&nbsp;
**[🗺️ Roadmap](#roadmap)** &nbsp;•&nbsp;
**[🤝 Contribute](#contributing)**

</div>

---

## 🧠 What is Catura AI?

**Catura AI is an open-source, multi-model AI workspace.** It brings chat, web search, memory, live data and code generation into one place, so you don't have to switch between tools.

> [!TIP]
> No setup needed to try it. Open the **[live app](https://catura.duckdns.org/)** and start chatting.

| 😩 The usual problem | 💡 What Catura AI does |
|---|---|
| Context gets lost | Keeps track of it with a memory layer |
| Answers go out of date | Searches the web when needed |
| You're tied to one model | Lets you pick from many models |
| Replies are hard to read | Renders clean Markdown and code blocks |
| Long waits for a full reply | Streams the response as it's generated |

---

<a name="features"></a>

## ✨ Features

<sub>Click any section to expand it.</sub>

<details open>
<summary><b>💬 Smart Chat</b></summary>
<br/>

- Real-time streaming with Server-Sent Events (SSE)
- **Thinking panel** for models that expose their reasoning
- Edit a message and move between its versions
- Collapse and expand long messages
- Automatic chat titles

</details>

<details>
<summary><b>🌐 Web Search and Live Data</b></summary>
<br/>

- Intent detection routes each request to the right tool
- Web search, weather, finance, news and sports integrations

</details>

<details>
<summary><b>🧩 Skills</b></summary>
<br/>

- Install skills directly from the chat
- Skills are described with YAML frontmatter
- Keyword-based routing picks the matching skill

</details>

<details>
<summary><b>🔐 Accounts and Security</b></summary>
<br/>

- Sign in with GitHub, Google or email (Supabase Auth)
- Session cookies set with `HttpOnly`, `Secure` and `SameSite=Strict`

</details>

<details>
<summary><b>🎨 Interface</b></summary>
<br/>

- Light and dark themes
- Icon-rail sidebar and modular settings panel
- Custom colour for your messages

</details>

<details>
<summary><b>📁 File Upload</b> &nbsp;<code>work in progress</code></summary>
<br/>

- Expanding toward document-aware AI

</details>

---

<a name="models"></a>

## 🤖 Models

| Family | Models | Connected through |
|---|---|---|
| **Google Gemini** | Gemini 4 Hydrogen, Gemini 3.5 Flash Lite | Google AI Studio |
| **Google Gemma** | Gemma 4 31B, Gemma 4 26B A4B | Google AI Studio |
| **Poolside** | Laguna XS 2.1, Laguna S 2.1 | Poolside |
| **NaraRouter** | Agnes 2.5 Flash, Muse Spark, Qwen 3.8 Max, OX Alpha Bynara | NaraRouter |
| **More** | Additional models in the in-app picker | OpenRouter, Puter |

> [!NOTE]
> The model list changes often. The in-app model picker is always the most current.

---

<a name="architecture"></a>

## 🏗️ Architecture

```mermaid
flowchart TD
    U(["👤 User"]) --> F["🖥️ Frontend<br/>HTML · CSS · JavaScript"]
    F --> B["⚡ FastAPI Backend"]
    B --> I{"🎯 Intent<br/>Detection"}
    I -->|live info| T["🌐 Search · Weather<br/>Finance · News · Sports"]
    I -->|skill match| S["🧩 Skills"]
    I -->|chat or code| M["🤖 Model Router"]
    T --> M
    S --> M
    M --> P["Google AI Studio · OpenRouter<br/>NaraRouter · Poolside · Puter"]
    B <--> D[("🗄️ Supabase<br/>Auth · Data")]
    P --> R(["✨ Streamed Markdown Reply"])
```

<details>
<summary><b>🔁 See the life of a message</b></summary>
<br/>

```mermaid
sequenceDiagram
    actor User
    participant UI as Frontend
    participant API as FastAPI
    participant Tools
    participant AI as AI Model

    User->>UI: Send a message
    UI->>API: Request a reply
    API->>API: Detect intent
    opt Needs live information
        API->>Tools: Fetch data
        Tools-->>API: Results
    end
    API->>AI: Prompt with context
    loop Streaming (SSE)
        AI-->>API: Tokens
        API-->>UI: Tokens
        UI-->>User: Live Markdown
    end
```

</details>

---

## 🛠️ Tech Stack

<div align="center">

<img src="https://skillicons.dev/icons?i=python,fastapi,js,html,css,supabase,postgres,git,github" alt="Python, FastAPI, JavaScript, HTML, CSS, Supabase, PostgreSQL, Git, GitHub" />

</div>

| Layer | Technology |
|---|---|
| **Frontend** | HTML, CSS, vanilla JavaScript |
| **Backend** | Python, FastAPI |
| **Database and Auth** | Supabase (PostgreSQL) |
| **AI** | Multiple providers (see [Models](#models)) |
| **Hosting** | Render, with a DuckDNS domain |

---

<a name="quick-start"></a>

## ⚙️ Quick Start

**You need:** Python 3, Git, a Supabase project and at least one AI provider API key.

**1. Clone the repository**

```bash
git clone https://github.com/Anidas-crypto/Catura-AI-by-Anirban.git
cd Catura-AI-by-Anirban
```

**2. Create a virtual environment and install**

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
pip install python-dotenv
```

**3. Add your keys** in a `.env` file

```env
SUPABASE_URL=your_supabase_url
SUPABASE_KEY=your_supabase_key
OPENROUTER_API_KEY=your_openrouter_key
GEMINI_API_KEY=your_google_ai_studio_key
```

> [!WARNING]
> Never commit your `.env` file. Add it to `.gitignore`.

**4. Run**

```bash
uvicorn main:app --reload --env-file .env
```

Then open **http://127.0.0.1:8000** 🎉

<details>
<summary><b>📂 Key files</b></summary>
<br/>

| File | Purpose |
|---|---|
| `main.py` | FastAPI backend and model routing |
| `index.html` | App layout and model picker |
| `logic.js` | Frontend behaviour and streaming |
| `style.css` | Styling and themes |
| `requirements.txt` | Python dependencies |

</details>

---

<a name="roadmap"></a>

## 🗺️ Roadmap

- [x] Multi-model chat with streaming
- [x] Web search and live data tools
- [x] Authentication
- [x] Skills system
- [ ] Persistent long-term memory
- [ ] Full file understanding
- [ ] Better reasoning pipelines
- [ ] Voice interaction
- [ ] Developer-focused AI tooling

---

<a name="contributing"></a>

## 🤝 Contributing

Ideas, bug reports and pull requests are all welcome.

1. **Fork** the repository
2. **Create** a branch: `git checkout -b feature/my-idea`
3. **Commit** your changes: `git commit -m "Add my idea"`
4. **Push** the branch: `git push origin feature/my-idea`
5. **Open** a pull request

[![Report a Bug](https://img.shields.io/badge/🐞_Report-a_Bug-ef4444?style=for-the-badge)](https://github.com/Anidas-crypto/Catura-AI-by-Anirban/issues/new)
[![Request a Feature](https://img.shields.io/badge/💡_Request-a_Feature-10b981?style=for-the-badge)](https://github.com/Anidas-crypto/Catura-AI-by-Anirban/issues/new)

### 👥 Contributors

<a href="https://github.com/Anidas-crypto/Catura-AI-by-Anirban/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=Anidas-crypto/Catura-AI-by-Anirban" alt="Contributors" />
</a>

---

## 📜 License

Released under the **Apache 2.0 License**. You can use, modify and share it, as long as you follow the license terms, such as keeping the license and copyright notices.

---

<div align="center">

### 👨‍💻 Built by Anirban Das

[![Portfolio](https://img.shields.io/badge/🌐_Portfolio-anirban.kesug.com-6366f1?style=for-the-badge)](https://anirban.kesug.com)

**If Catura AI helps you, give it a ⭐. It helps others find the project.**

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:10b981,50:8b5cf6,100:6366f1&height=120&section=footer" width="100%" alt="" />

</div>