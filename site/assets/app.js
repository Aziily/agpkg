// Interactive visual graphics & controller for agpkg — Kinetic Daylight Engineering
(() => {
  const DATA = window.AGPKG_SITE_DATA;
  if (!DATA) return;

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const reducedMotionQuery = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)")
    : null;
  const reducedMotion = () => Boolean(reducedMotionQuery && reducedMotionQuery.matches);

  // =========================================================================
  // 0. SHARED AMBIENT AUTO-CHOREOGRAPHY SCHEDULER (REDUCED-MOTION SAFE)
  // =========================================================================
  const ambientControllers = [];
  function createAmbientCycle({ intervalMs, container, onStep, onPauseChange }) {
    let timer = null;
    let hovered = false;
    let visible = true;

    const isPaused = () => hovered || document.hidden || !visible || reducedMotion();

    const notify = () => {
      if (container) container.classList.toggle("is-paused", hovered || reducedMotion());
      if (onPauseChange) onPauseChange(hovered, reducedMotion());
    };

    const stop = () => {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
    };

    const start = () => {
      stop();
      if (reducedMotion()) {
        notify();
        return;
      }
      timer = setInterval(() => {
        if (!isPaused()) onStep();
      }, intervalMs);
      notify();
    };

    const reset = () => {
      if (reducedMotion()) return;
      start();
    };

    if (container) {
      container.style.setProperty("--cycle-dur", `${(intervalMs / 1000).toFixed(2)}s`);
      container.addEventListener("mouseenter", () => { hovered = true; notify(); });
      container.addEventListener("mouseleave", () => { hovered = false; notify(); });
      container.addEventListener("focusin", () => { hovered = true; notify(); });
      container.addEventListener("focusout", () => { hovered = false; notify(); });

      if ("IntersectionObserver" in window) {
        const io = new IntersectionObserver((entries) => {
          entries.forEach((en) => { visible = en.isIntersecting; });
        }, { threshold: 0.08 });
        io.observe(container);
      }
    }

    const ctrl = { start, stop, reset, setHovered: (v) => { hovered = v; notify(); } };
    ambientControllers.push(ctrl);
    start();
    return ctrl;
  }

  function restartPillProgress(root) {
    if (!root || reducedMotion()) return;
    const bar = root.querySelector(".active .pill-progress");
    if (!bar) return;
    bar.style.animation = "none";
    void bar.offsetWidth;
    bar.style.animation = "";
  }

  if (reducedMotionQuery && typeof reducedMotionQuery.addEventListener === "function") {
    reducedMotionQuery.addEventListener("change", () => {
      if (reducedMotion()) {
        ambientControllers.forEach((c) => c.stop());
      } else {
        ambientControllers.forEach((c) => c.start());
      }
    });
  }

  function esc(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // =========================================================================
  // 1. LIGHT-MODE-DEFAULT THEME TOGGLE & MOBILE DRAWER
  // =========================================================================
  const THEME_KEY = "agpkg-site-theme-v4";
  const themeBtn = $("#themeToggleBtn");
  const themeLabel = $("#themeToggleLabel");
  const mobileThemeBtn = $("#mobileThemeBtn");

  const applyTheme = (theme) => {
    const resolved = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", resolved);
    if (themeLabel) themeLabel.textContent = resolved === "dark" ? "Switch to light mode" : "Switch to dark mode";
    if (mobileThemeBtn) mobileThemeBtn.textContent = resolved === "dark" ? "Light mode" : "Dark mode";
    try { localStorage.setItem(THEME_KEY, resolved); } catch {}
  };

  let initTheme = "light";
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "dark" || saved === "light") initTheme = saved;
  } catch {}
  applyTheme(initTheme);

  const toggleTheme = () => {
    const cur = document.documentElement.getAttribute("data-theme");
    applyTheme(cur === "dark" ? "light" : "dark");
  };
  if (themeBtn) themeBtn.addEventListener("click", toggleTheme);
  if (mobileThemeBtn) mobileThemeBtn.addEventListener("click", toggleTheme);

  // Mobile Drawer
  const mobileMenuBtn = $("#mobileMenuBtn");
  const mobileDrawer = $("#mobileDrawer");
  const setDrawerOpen = (open) => {
    if (!mobileMenuBtn || !mobileDrawer) return;
    mobileMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    mobileDrawer.setAttribute("aria-hidden", open ? "false" : "true");
    mobileDrawer.classList.toggle("open", open);
  };
  if (mobileMenuBtn && mobileDrawer) {
    mobileMenuBtn.addEventListener("click", () => setDrawerOpen(!mobileDrawer.classList.contains("open")));
    $$(".mobile-nav-link", mobileDrawer).forEach((l) => l.addEventListener("click", () => setDrawerOpen(false)));
    window.addEventListener("resize", () => { if (window.innerWidth > 1100) setDrawerOpen(false); });
  }

  // Truthful Copy Buttons
  const copyTimers = new WeakMap();
  function wireCopyButtons(root = document) {
    $$("[data-copy-target]", root).forEach((btn) => {
      if (btn.dataset.copyWired === "1") return;
      btn.dataset.copyWired = "1";
      btn.addEventListener("click", async () => {
        const targetId = btn.getAttribute("data-copy-target");
        const el = targetId ? document.getElementById(targetId) : null;
        if (!el) return;
        const prev = copyTimers.get(btn);
        if (prev) clearTimeout(prev);
        const def = btn.getAttribute("data-default-label") || "Copy";
        const text = el.textContent.trim();
        let ok = false;
        try {
          if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            await navigator.clipboard.writeText(text);
            ok = true;
          }
        } catch { ok = false; }
        btn.textContent = ok ? "✓ Copied" : "Copy failed";
        const tid = setTimeout(() => {
          btn.textContent = btn.getAttribute("data-default-label") || def;
          copyTimers.delete(btn);
        }, 1600);
        copyTimers.set(btn, tid);
      });
    });
  }
  wireCopyButtons();

  // =========================================================================
  // 2. CHAPTER 1 · LIVE-ANIMATED INTERACTIVE ISOLATION ARCHITECTURE STAGE
  // =========================================================================
  const HERO_SPECS = {
    nanolize: {
      label: "nanolize",
      coord: "optimize::nvlabs::nanolize",
      podBadge: "51 MCP · private .venv",
      roles: ["@discover", "@run (4-role)", "@verify [RO]"],
      hostPeak: "14.7k",
      ringPct: 16,
      meta: "optimize::nvlabs::nanolize · 51 MCP tools strictly scoped to worktree pod",
      result: "14.7k host peak · −52.0% median shrink · 0 host edits",
      diffLines: ["−412 redundant tokens", "+5,495 pytest PASS", "SHA-256 tests/ intact"],
      accent: "#10B981",
      podAccent: "#6366F1",
    },
    agentless: {
      label: "agentless",
      coord: "build::openautocoder::agentless",
      podBadge: "3-stage RO/RW split",
      roles: ["@localizer [RO]", "@repairer [RW]", "@validator [RO]"],
      hostPeak: "16.7k",
      ringPct: 19,
      meta: "build::openautocoder::agentless · tests/** frozen with O_NOFOLLOW SHA-256",
      result: "16.7k host peak · 6/6 @300s · 0 pre-verify host edits",
      diffLines: ["−3 faulty parser branch", "+4 minimal fix span", "tests/ SHA-256 verified"],
      accent: "#6366F1",
      podAccent: "#4F46E5",
    },
    serena: {
      label: "serena",
      coord: "code-nav::oraios::serena",
      podBadge: "21 Pyright LSP MCP",
      roles: ["@navigator [RO]", "@editor [RW]", "0600 restore"],
      hostPeak: "20.4k",
      ringPct: 23,
      meta: "code-nav::oraios::serena · isolated SERENA_HOME · 0 .serena/ host debris",
      result: "20.4k host peak · 123 LSP calls (4/4 @300s) · 0 debris",
      diffLines: ["~AST symbol rename", "+16 cross-file refs", "0600 MCP restored"],
      accent: "#0284C7",
      podAccent: "#38BDF8",
    },
    researchboost: {
      label: "researchboost",
      coord: "optimize::dagroup-pku::researchboost",
      podBadge: "6 skill cards · 4-Gate",
      roles: ["@formulator", "freeze judge", "@optimizer"],
      hostPeak: "13.5k",
      ringPct: 14,
      meta: "optimize::dagroup-pku::researchboost · formulation/ stripped & git sealed",
      result: "13.5k host peak · 473.4× median speedup · 0 host edits",
      diffLines: ["+NumPy vectorized kernel", "+473.4× A-B-A timing", "3σ numerics PASS"],
      accent: "#D97706",
      podAccent: "#F59E0B",
    },
  };

  const HERO_SPEC_ORDER = ["nanolize", "agentless", "serena", "researchboost"];
  let activeHeroSpec = "nanolize";
  let heroPulseEpoch = 0;

  function renderHeroStage(specKey) {
    const host = $("#heroIsolationStage");
    if (!host) return;
    const s = HERO_SPECS[specKey] || HERO_SPECS.nanolize;
    const noAnim = reducedMotion();
    const ringCirc = 2 * Math.PI * 30;
    const ringOffset = (ringCirc * (1 - s.ringPct / 100)).toFixed(1);
    const uid = `h${heroPulseEpoch}`;

    const motionOut1 = noAnim ? "" : `<animateMotion dur="2.6s" repeatCount="indefinite" begin="0s"><mpath href="#${uid}-outbound"/></animateMotion>`;
    const motionOut2 = noAnim ? "" : `<animateMotion dur="2.6s" repeatCount="indefinite" begin="-1.3s"><mpath href="#${uid}-outbound"/></animateMotion>`;
    const motionRet1 = noAnim ? "" : `<animateMotion dur="2.8s" repeatCount="indefinite" begin="-0.4s"><mpath href="#${uid}-return"/></animateMotion>`;
    const motionRet2 = noAnim ? "" : `<animateMotion dur="2.8s" repeatCount="indefinite" begin="-1.8s"><mpath href="#${uid}-return"/></animateMotion>`;
    const motionPatch = noAnim ? "" : `<animateMotion dur="1.8s" repeatCount="indefinite" begin="-0.6s"><mpath href="#${uid}-toPatch"/></animateMotion>`;

    host.innerHTML = `
      <svg viewBox="0 0 760 510" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Interactive illustration: Host Session isolated across a luminous mint membrane from the ${esc(s.label)} ephemeral worktree pod and verified by the Host SHA-256 Gate">
        <defs>
          <linearGradient id="${uid}-outGrad" x1="150" y1="185" x2="540" y2="185" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#6366F1"/>
            <stop offset="50%" stop-color="#38BDF8"/>
            <stop offset="100%" stop-color="#10B981"/>
          </linearGradient>
          <linearGradient id="${uid}-retGrad" x1="560" y1="360" x2="210" y2="390" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#10B981"/>
            <stop offset="100%" stop-color="#059669"/>
          </linearGradient>
          <linearGradient id="${uid}-memGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#26D9A3" stop-opacity="0.04"/>
            <stop offset="22%" stop-color="#26D9A3" stop-opacity="0.28"/>
            <stop offset="50%" stop-color="#38BDF8" stop-opacity="0.20"/>
            <stop offset="78%" stop-color="#26D9A3" stop-opacity="0.30"/>
            <stop offset="100%" stop-color="#26D9A3" stop-opacity="0.04"/>
          </linearGradient>
          <linearGradient id="${uid}-podTop" x1="450" y1="70" x2="710" y2="290" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="${s.podAccent}" stop-opacity="0.22"/>
            <stop offset="100%" stop-color="#10B981" stop-opacity="0.14"/>
          </linearGradient>
          <filter id="${uid}-glow" x="-60%" y="-60%" width="220%" height="220%">
            <feGaussianBlur stdDeviation="3.5" result="blur"/>
            <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
          </filter>
          <filter id="${uid}-cardShadow" x="-15%" y="-15%" width="130%" height="145%">
            <feDropShadow dx="0" dy="14" stdDeviation="14" flood-color="#0F172A" flood-opacity="0.10"/>
          </filter>
        </defs>

        <!-- =======================================================
             SIGNAL PATHS (Outbound Dispatch + Verified Return Arc)
             ======================================================= -->
        <path id="${uid}-outbound" d="M 218 168 C 308 118, 374 118, 444 166" stroke="url(#${uid}-outGrad)" stroke-width="2.6" stroke-linecap="round" opacity="0.88"/>
        <path d="M 218 168 C 308 118, 374 118, 444 166" stroke="url(#${uid}-outGrad)" stroke-width="8" stroke-linecap="round" opacity="0.14"/>

        <path id="${uid}-return" d="M 434 314 C 384 326, 344 358, 288 386" stroke="url(#${uid}-retGrad)" stroke-width="2.5" stroke-dasharray="6 5" class="${noAnim ? "" : "anim-dash"}" opacity="0.90"/>
        <path id="${uid}-toPatch" d="M 288 408 H 384" stroke="#10B981" stroke-width="2.4" opacity="0.82"/>

        <!-- =======================================================
             OBJECT 1: HOST SESSION PLATFORM (LEFT · UNCHANGED)
             ======================================================= -->
        <g filter="url(#${uid}-cardShadow)">
          <!-- Isometric Base Stack -->
          <path d="M40 236 L142 194 L244 236 L142 278 Z" fill="var(--svg-platform-side)" stroke="var(--svg-platform-edge)" stroke-width="1.4"/>
          <path d="M40 218 L142 176 L244 218 L142 260 Z" fill="var(--svg-platform-top)" stroke="var(--svg-platform-edge)" stroke-width="1.5"/>
          <path d="M84 218 L118 204 L146 215" stroke="var(--accent-verify)" stroke-width="1.4" opacity="0.58"/>
          <path d="M168 206 L202 220" stroke="var(--accent-indigo)" stroke-width="1.4" opacity="0.48"/>

          <!-- Floating Host Telemetry Glass Card -->
          <rect x="30" y="64" width="214" height="130" rx="18" fill="var(--svg-card-fill)" stroke="var(--svg-card-stroke)" stroke-width="1.5"/>
          <rect x="31" y="65" width="212" height="32" rx="17" fill="var(--tint-verify)" opacity="0.72"/>
          <circle cx="48" cy="81" r="4.5" fill="#10B981"/>
          <text x="60" y="85" font-family="Plus Jakarta Sans, sans-serif" font-size="13" font-weight="800" fill="var(--ink)">Host Session</text>
          <text x="230" y="85" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="700" fill="var(--accent-verify)">FLAT CTX</text>

          <!-- Emerald Flat Context Ring -->
          <g transform="translate(80, 142)">
            <circle cx="0" cy="0" r="30" stroke="var(--surface-inset)" stroke-width="6.5"/>
            <circle cx="0" cy="0" r="30" stroke="#10B981" stroke-width="6.5" stroke-linecap="round"
                    stroke-dasharray="${ringCirc.toFixed(1)}" stroke-dashoffset="${ringOffset}"
                    transform="rotate(-90)"/>
            <text x="0" y="2" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="14" font-weight="800" fill="var(--ink)">${esc(s.hostPeak)}</text>
            <text x="0" y="15" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" font-weight="600" fill="var(--ink-secondary)">PEAK</text>
          </g>

          <!-- Host Status Micro Badges -->
          <g transform="translate(122, 114)">
            <rect x="0" y="0" width="110" height="24" rx="7" fill="var(--canvas)" stroke="var(--svg-card-stroke)"/>
            <text x="10" y="15.5" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="700" fill="var(--accent-verify)">0 MCP tools</text>
            <rect x="0" y="30" width="110" height="24" rx="7" fill="var(--canvas)" stroke="var(--svg-card-stroke)"/>
            <text x="10" y="45.5" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="700" fill="var(--ink)">0 host edits</text>
          </g>
        </g>

        <!-- =======================================================
             OBJECT 2: LUMINOUS OPTICAL ISOLATION MEMBRANE (CENTER)
             ======================================================= -->
        <g>
          <rect x="322" y="32" width="40" height="404" rx="20" fill="url(#${uid}-memGrad)"/>
          <path d="M342 30 L342 436" stroke="var(--svg-membrane-stroke)" stroke-width="2.6" stroke-dasharray="5 4" class="${noAnim ? "" : "anim-dash"}"/>
          <path d="M333 52 L333 416" stroke="#26D9A3" stroke-width="1.1" opacity="0.45"/>
          <path d="M351 52 L351 416" stroke="#38BDF8" stroke-width="1.1" opacity="0.45"/>

          <!-- Crossing Ripple Ring (Outbound) -->
          <circle cx="342" cy="130" r="10" stroke="#26D9A3" stroke-width="1.8" fill="var(--tint-verify)"/>
          <circle cx="342" cy="130" r="18" stroke="#26D9A3" stroke-width="1.1" opacity="0.40"/>

          <!-- Opaque Floating Outbound Pill (Routed cleanly ABOVE curve, zero intersection!) -->
          <g transform="translate(274, 72)">
            <rect x="0" y="0" width="136" height="26" rx="13" fill="var(--svg-card-fill)" stroke="var(--border-indigo)" stroke-width="1.3"/>
            <text x="68" y="16.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="700" fill="var(--accent-indigo)">prepare --freeze →</text>
          </g>

          <!-- Membrane Vertical Pill Label -->
          <g transform="translate(342, 256) rotate(-90)">
            <rect x="-78" y="-13" width="156" height="26" rx="13" fill="var(--svg-card-fill)" stroke="var(--border-verify)" stroke-width="1.4"/>
            <text x="0" y="4" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="700" letter-spacing="0.06em" fill="var(--accent-verify)">ISOLATION MEMBRANE</text>
          </g>
        </g>

        <!-- =======================================================
             OBJECT 3: SUSPENDED EPHEMERAL WORKTREE POD (RIGHT · ENLARGED FOCAL POINT)
             ======================================================= -->
        <g class="${noAnim ? "" : "anim-float"}" filter="url(#${uid}-cardShadow)">
          <rect x="420" y="40" width="314" height="274" rx="24" fill="var(--svg-card-fill)" stroke="var(--svg-pod-stroke)" stroke-width="2"/>
          <path d="M421 64 C421 50.7 431.7 40 445 40 H709 C722.3 40 733 50.7 733 64 V86 H421 V64 Z" fill="url(#${uid}-podTop)"/>
          <path d="M432 58 V50 H440 M722 58 V50 H714 M432 296 V304 H440 M722 296 V304 H714" stroke="${s.podAccent}" stroke-width="1.8" stroke-linecap="round" opacity="0.7"/>

          <text x="442" y="68" font-family="Plus Jakarta Sans, sans-serif" font-size="13.5" font-weight="800" fill="var(--ink)">Ephemeral Worktree Pod</text>
          <rect x="624" y="52" width="96" height="24" rx="12" fill="var(--svg-card-fill)" stroke="var(--border-indigo)" stroke-width="1.2"/>
          <text x="672" y="67.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700" fill="var(--accent-indigo)">git-worktree</text>

          <!-- Suspended Specialist Core Chip -->
          <rect x="442" y="102" width="270" height="68" rx="15" fill="var(--canvas)" stroke="${s.podAccent}" stroke-width="1.7"/>
          <rect x="454" y="115" width="42" height="42" rx="11" fill="${s.podAccent}" opacity="0.18"/>
          <path d="M475 123 L487 130 V142 L475 149 L463 142 V130 Z" stroke="${s.podAccent}" stroke-width="2.1" fill="var(--svg-card-fill)"/>
          <circle cx="475" cy="136" r="3.6" fill="${s.podAccent}"/>
          <text x="508" y="131" font-family="Plus Jakarta Sans, sans-serif" font-size="16" font-weight="800" fill="var(--ink)">${esc(s.label)}</text>
          <text x="508" y="151" font-family="JetBrains Mono, monospace" font-size="11" font-weight="600" fill="var(--ink-secondary)">${esc(s.podBadge)}</text>

          <!-- Active Subagent Role Pills inside Pod -->
          <g transform="translate(442, 184)">
            ${s.roles.map((r, i) => `
              <rect x="${i * 92}" y="0" width="86" height="28" rx="8" fill="${i === 1 ? "var(--tint-indigo)" : "var(--canvas)"}" stroke="${i === 1 ? "var(--border-indigo)" : "var(--svg-card-stroke)"}"/>
              <text x="${i * 92 + 43}" y="17.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="${i === 1 ? "var(--accent-indigo)" : "var(--ink)"}">${esc(r)}</text>
            `).join("")}
          </g>

          <!-- Miniature Code Wafers + Frozen Amber Test Wafer -->
          <g transform="translate(442, 226)">
            <rect x="0" y="0" width="132" height="68" rx="12" fill="var(--canvas)" stroke="var(--svg-card-stroke)"/>
            <text x="12" y="19" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700" fill="var(--ink-secondary)">PRIVATE .VENV</text>
            <rect x="12" y="29" width="82" height="5.5" rx="2.8" fill="${s.podAccent}" opacity="0.65"/>
            <rect x="12" y="40" width="104" height="5.5" rx="2.8" fill="var(--border)"/>
            <rect x="12" y="51" width="64" height="5.5" rx="2.8" fill="#10B981" opacity="0.8"/>

            <rect x="142" y="0" width="128" height="68" rx="12" fill="var(--tint-amber)" stroke="var(--border-amber)" stroke-width="1.4"/>
            <text x="154" y="19" font-family="JetBrains Mono, monospace" font-size="10" font-weight="800" fill="var(--accent-amber)">FROZEN tests/</text>
            <text x="154" y="36" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="600" fill="var(--ink)">O_NOFOLLOW</text>
            <rect x="154" y="44" width="102" height="16" rx="6" fill="var(--svg-card-fill)"/>
            <text x="205" y="55" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" font-weight="800" fill="var(--accent-amber)">SHA-256 LOCK</text>
          </g>
        </g>

        <!-- =======================================================
             OBJECT 4: HOST SHA-256 SCANNING GATE (LOWER LEFT · OUTSIDE POD)
             ======================================================= -->
        <g filter="url(#${uid}-cardShadow)">
          <rect x="36" y="346" width="252" height="122" rx="20" fill="var(--svg-card-fill)" stroke="var(--border-verify)" stroke-width="1.8"/>
          <g transform="translate(88, 407)">
            <circle cx="0" cy="0" r="32" fill="var(--tint-verify)" opacity="0.82"/>
            <circle cx="0" cy="0" r="26" stroke="#10B981" stroke-width="1.8" stroke-dasharray="5 4" class="${noAnim ? "" : "anim-spin"}"/>
            <circle cx="0" cy="0" r="16" fill="var(--svg-card-fill)" stroke="#10B981" stroke-width="2"/>
            <path d="M-6 0.5 L-1.5 5 L7 -5" stroke="var(--accent-verify)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
            <line x1="-22" y1="0" x2="22" y2="0" stroke="#10B981" stroke-width="1.8" opacity="0.75" class="${noAnim ? "" : "anim-scan"}"/>
          </g>
          <text x="134" y="378" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="800" fill="var(--accent-verify)">HOST GATE (OUTSIDE)</text>
          <text x="134" y="400" font-family="Plus Jakarta Sans, sans-serif" font-size="15.5" font-weight="800" fill="var(--ink)">agpkg verify</text>
          <text x="134" y="420" font-family="JetBrains Mono, monospace" font-size="10.4" font-weight="600" fill="var(--ink-secondary)">0 API keys · SHA-256</text>
          <rect x="134" y="432" width="136" height="24" rx="8" fill="var(--tint-verify)"/>
          <text x="202" y="447.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10.4" font-weight="800" fill="var(--accent-verify)">PASS · 0 TAMPER</text>
        </g>

        <!-- =======================================================
             OBJECT 5: FLOATING VERIFIED CLEAN DIFF CARD (LOWER RIGHT)
             ======================================================= -->
        <g transform="translate(384, 342)" filter="url(#${uid}-cardShadow)">
          <g class="${noAnim ? "" : "anim-float-alt"}">
            <rect x="0" y="0" width="248" height="128" rx="18" fill="var(--svg-card-fill)" stroke="var(--svg-card-stroke)" stroke-width="1.5"/>
            <rect x="14" y="14" width="132" height="20" rx="6" fill="var(--tint-verify)"/>
            <text x="22" y="27.5" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="800" fill="var(--accent-verify)">VERIFIED PATCH</text>
            <circle cx="222" cy="24" r="11" fill="#10B981"/>
            <path d="M217 24.2 L220.5 27.6 L227.5 20.6" stroke="#FFFFFF" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>
            ${s.diffLines.map((line, i) => `
              <rect x="14" y="${44 + i * 25}" width="220" height="20" rx="6" fill="${line.startsWith("−") ? "var(--tint-danger)" : line.startsWith("+") ? "var(--tint-verify)" : "var(--canvas)"}"/>
              <text x="22" y="${57.5 + i * 25}" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="700" fill="${line.startsWith("−") ? "var(--accent-danger)" : line.startsWith("+") ? "var(--accent-verify)" : "var(--ink)"}">${esc(line)}</text>
            `).join("")}
          </g>
        </g>

        <!-- =======================================================
             ANIMATED TRAVELING PHOTON PACKETS (NEGATIVE BEGIN = ZERO (0,0) ARTIFACTS)
             ======================================================= -->
        <circle r="5.5" fill="#6366F1" filter="url(#${uid}-glow)" ${noAnim ? 'cx="349" cy="122"' : ""}>${motionOut1}</circle>
        <circle r="4" fill="#38BDF8" filter="url(#${uid}-glow)" ${noAnim ? 'cx="286" cy="134"' : ""}>${motionOut2}</circle>
        <circle r="5.2" fill="#10B981" filter="url(#${uid}-glow)" ${noAnim ? 'cx="362" cy="346"' : ""}>${motionRet1}</circle>
        <circle r="3.6" fill="#26D9A3" filter="url(#${uid}-glow)" ${noAnim ? 'cx="318" cy="372"' : ""}>${motionRet2}</circle>
        <circle r="4" fill="#10B981" filter="url(#${uid}-glow)" ${noAnim ? 'cx="336" cy="408"' : ""}>${motionPatch}</circle>
      </svg>
    `;

    const metaEl = $("#heroSpecMeta");
    const resEl = $("#heroSpecResult");
    if (metaEl) metaEl.textContent = s.meta;
    if (resEl) resEl.textContent = s.result;

    // Mobile-native stacked architecture diagram (<=600px, >=13px typography)
    const mobHost = $("#heroMobileStack");
    if (mobHost) {
      mobHost.innerHTML = `
        <div class="hm-card">
          <div class="hm-head">
            <span class="hm-title"><span class="t-dot is-emerald"></span>Host Session</span>
            <span class="hm-pill mono">${esc(s.hostPeak)} PEAK · FLAT CTX</span>
          </div>
          <div class="hm-chips mono">
            <span class="hm-chip is-verify">0 MCP tools</span>
            <span class="hm-chip">0 host edits</span>
          </div>
        </div>
        <div class="hm-membrane mono">ISOLATION MEMBRANE · prepare --freeze ↓</div>
        <div class="hm-card is-pod">
          <div class="hm-head">
            <span class="hm-title">${esc(s.label)} · Ephemeral Pod</span>
            <span class="hm-pill is-indigo mono">git-worktree</span>
          </div>
          <div class="hm-chips mono">
            ${s.roles.map((r) => `<span class="hm-chip">${esc(r)}</span>`).join("")}
            <span class="hm-chip is-amber">FROZEN tests/ · SHA-256</span>
          </div>
        </div>
        <div class="hm-card is-gate">
          <div class="hm-head">
            <span class="hm-title">Host Gate · agpkg verify</span>
            <span class="hm-pill mono">PASS · 0 TAMPER</span>
          </div>
          <div class="hm-diff-list mono">
            ${s.diffLines.map((line) => `
              <div class="hm-diff-line ${line.startsWith("−") ? "is-del" : line.startsWith("+") ? "is-add" : ""}">${esc(line)}</div>
            `).join("")}
          </div>
        </div>
      `;
    }
  }

  function setHeroSpec(specKey) {
    activeHeroSpec = specKey;
    $$("[data-hero-spec]").forEach((b) => {
      const on = b.getAttribute("data-hero-spec") === specKey;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    heroPulseEpoch++;
    renderHeroStage(activeHeroSpec);
    restartPillProgress($("#heroSpecPills"));
  }

  const heroStageCol = $("#heroStageCol");
  const heroCycle = createAmbientCycle({
    intervalMs: 4500,
    container: heroStageCol,
    onStep: () => {
      const idx = HERO_SPEC_ORDER.indexOf(activeHeroSpec);
      setHeroSpec(HERO_SPEC_ORDER[(idx + 1) % HERO_SPEC_ORDER.length]);
    },
  });

  $$("[data-hero-spec]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setHeroSpec(btn.getAttribute("data-hero-spec"));
      heroCycle.reset();
    });
  });

  renderHeroStage(activeHeroSpec);
  restartPillProgress($("#heroSpecPills"));

  // =========================================================================
  // 3. COLLAPSED FLOATING 38s DEMO VIDEO MODAL + 5 CHAPTER JUMP PILLS
  // =========================================================================
  const demoModal = $("#demoModal");
  const closeDemoModalBtn = $("#closeDemoModalBtn");
  const heroWatchBtn = $("#heroWatchCinemaLink");
  const footerWatchLink = $("#footerWatchDemoLink");
  const launchVideo = $("#launchVideo");
  const playOverlay = $("#cinemaPlayOverlay");
  const chapterPills = $$(".chapter-pill", $("#cinemaChapters") || document);

  function startCinemaAt(seconds) {
    if (!launchVideo) return;
    launchVideo.controls = true;
    if (playOverlay) playOverlay.classList.add("is-hidden");
    if (typeof seconds === "number") {
      try { launchVideo.currentTime = seconds; } catch {}
    }
    const p = launchVideo.play();
    if (p && typeof p.catch === "function") p.catch(() => {});
  }

  function openDemoModal() {
    if (!demoModal) return;
    setDrawerOpen(false);
    const sm = $("#searchModal");
    if (sm) sm.classList.remove("open");
    demoModal.classList.add("open");
    document.body.classList.add("modal-open");
    if (closeDemoModalBtn) setTimeout(() => closeDemoModalBtn.focus(), 30);
  }

  function closeDemoModal() {
    if (!demoModal || !demoModal.classList.contains("open")) return;
    if (launchVideo) {
      try { launchVideo.pause(); } catch {}
    }
    demoModal.classList.remove("open");
    document.body.classList.remove("modal-open");
    if (location.hash === "#launch-demo" && history.replaceState) {
      try { history.replaceState(null, "", location.pathname + location.search); } catch {}
    }
  }

  if (heroWatchBtn) {
    heroWatchBtn.addEventListener("click", (e) => {
      e.preventDefault();
      openDemoModal();
    });
  }
  if (footerWatchLink) {
    footerWatchLink.addEventListener("click", (e) => {
      e.preventDefault();
      openDemoModal();
    });
  }
  if (closeDemoModalBtn) closeDemoModalBtn.addEventListener("click", closeDemoModal);
  if (demoModal) {
    demoModal.addEventListener("click", (e) => {
      if (e.target === demoModal) closeDemoModal();
    });
  }
  const checkLaunchDemoHash = () => {
    if (location.hash === "#launch-demo") openDemoModal();
  };
  window.addEventListener("hashchange", checkLaunchDemoHash);
  checkLaunchDemoHash();

  if (playOverlay && launchVideo) {
    playOverlay.addEventListener("click", () => startCinemaAt());
    launchVideo.addEventListener("play", () => {
      launchVideo.controls = true;
      playOverlay.classList.add("is-hidden");
    });
    launchVideo.addEventListener("ended", () => {
      playOverlay.classList.remove("is-hidden");
    });
    launchVideo.addEventListener("timeupdate", () => {
      const t = launchVideo.currentTime || 0;
      let activeIdx = 0;
      chapterPills.forEach((pill, i) => {
        const seek = Number(pill.getAttribute("data-seek") || 0);
        if (t >= seek - 0.25) activeIdx = i;
      });
      chapterPills.forEach((pill, i) => pill.classList.toggle("active", i === activeIdx));
    });
  }
  chapterPills.forEach((pill) => {
    pill.addEventListener("click", () => {
      const sec = Number(pill.getAttribute("data-seek") || 0);
      chapterPills.forEach((p) => p.classList.toggle("active", p === pill));
      startCinemaAt(sec);
    });
  });

  // =========================================================================
  // 4. CHAPTER 2 · 4-TILE AMBIENT SELF-ANIMATING VISUAL BENTO (ZERO BUTTONS)
  // =========================================================================

  // --- Bento Tile 1: $AGPKG_HOME Lifecycle Capsule (Provision -> Run -> Teardown) ---
  const CAPSULE_PHASES = [
    {
      label: "Provision worktree",
      pillClass: "is-indigo",
      op: "0.94",
      lift: "-5",
      worktreeTitle: "git worktree --detach",
      worktreeSub: "Clean clone · 0600 MCP",
      worktreeTone: "#6366F1",
      worktreeBorder: "var(--border-indigo)",
      running: false,
    },
    {
      label: "Isolated execution",
      pillClass: "",
      op: "1",
      lift: "0",
      worktreeTitle: "runs/<run_id>/worktree",
      worktreeSub: "Specialist active · host 0B touched",
      worktreeTone: "#10B981",
      worktreeBorder: "var(--border-verify)",
      running: true,
    },
    {
      label: "Clean teardown",
      pillClass: "",
      op: "0.18",
      lift: "-18",
      worktreeTitle: "Worktree Reaped ✓",
      worktreeSub: "0 debris · 0 host files altered",
      worktreeTone: "#10B981",
      worktreeBorder: "var(--border-verify)",
      running: false,
    },
  ];
  let capsulePhaseIdx = reducedMotion() ? 1 : 0;

  function renderBentoCapsule() {
    const host = $("#bentoCapsuleSvg");
    const phasePill = $("#bentoCapsulePhase");
    if (!host) return;
    const p = CAPSULE_PHASES[capsulePhaseIdx] || CAPSULE_PHASES[1];
    const noAnim = reducedMotion();

    if (phasePill) {
      phasePill.textContent = p.label;
      phasePill.className = `bento-phase-pill mono ${p.pillClass}`;
    }

    host.innerHTML = `
      <svg viewBox="0 0 560 258" fill="none" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="capMint" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stop-color="#10B981" stop-opacity="0.22"/>
            <stop offset="100%" stop-color="#38BDF8" stop-opacity="0.12"/>
          </linearGradient>
          <linearGradient id="capIndigo" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stop-color="#6366F1" stop-opacity="0.24"/>
            <stop offset="100%" stop-color="#818CF8" stop-opacity="0.08"/>
          </linearGradient>
        </defs>

        <!-- Left Exploded Isometric Capsule Stack -->
        <g transform="translate(16, 4)">
          <!-- Ephemeral Upper Layers (Smooth Lifecycle Transition) -->
          <g class="${noAnim ? "" : "anim-breathe"}" style="transition: opacity 0.55s ease, transform 0.55s ease; opacity: ${p.op}; transform: translateY(${p.lift}px);">
            <!-- Layer 1: Ephemeral Worktree -->
            <path d="M136 126 L248 92 L248 100 L136 134 L24 100 L24 92 Z" fill="url(#capIndigo)"/>
            <path d="M136 126 L248 92 L136 58 L24 92 Z" fill="var(--tint-indigo)" stroke="${p.running ? "#10B981" : "#6366F1"}" stroke-width="${p.running ? 2 : 1.6}"/>
            <text x="136" y="96" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700" fill="${p.running ? "var(--accent-verify)" : "var(--accent-indigo)"}">${p.running ? "ISOLATED WORKTREE ACTIVE" : "EPHEMERAL GIT WORKTREE"}</text>

            <!-- Layer 2: Private .venv & Scoped Shims -->
            <path d="M136 76 L248 42 L248 50 L136 84 L24 50 L24 42 Z" fill="url(#capMint)"/>
            <path d="M136 76 L248 42 L136 8 L24 42 Z" fill="var(--tint-verify)" stroke="#10B981" stroke-width="1.6"/>
            <text x="136" y="46" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700" fill="var(--accent-verify)">PRIVATE .VENV · 40-CHAR SHA</text>

            <!-- Registration Pins -->
            <line x1="136" y1="100" x2="136" y2="152" stroke="#10B981" stroke-width="1.4" stroke-dasharray="3 3" class="${noAnim ? "" : "anim-dash"}"/>
          </g>

          <!-- Permanent Zero-Touch Optical Shield Plane -->
          <path d="M136 184 L254 146 L136 108 L18 146 Z" fill="var(--tint-verify)" stroke="#10B981" stroke-width="1.8" stroke-dasharray="5 3"/>
          <text x="136" y="150" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="11.5" font-weight="800" fill="var(--accent-verify)">ZERO-TOUCH SHIELD</text>

          <!-- Host Global Dotfiles Protected Below -->
          <g transform="translate(6, 202)">
            ${["~/.claude", "~/.codex", "~/.dsh", "~/.gemini"].map((f, i) => `
              <rect x="${i * 66}" y="0" width="61" height="28" rx="9" fill="var(--svg-card-fill)" stroke="var(--border-verify)" stroke-width="1.2"/>
              <text x="${i * 66 + 30.5}" y="17.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="700" fill="var(--ink-secondary)">${f}</text>
            `).join("")}
          </g>
        </g>

        <!-- Right Callout Stack (Widened for generous >=14px clearance) -->
        <g transform="translate(302, 26)">
          <rect x="0" y="0" width="244" height="54" rx="14" fill="var(--svg-card-fill)" stroke="${capsulePhaseIdx === 0 ? "var(--border-verify)" : "var(--border)"}" stroke-width="${capsulePhaseIdx === 0 ? 1.6 : 1}"/>
          <circle cx="20" cy="27" r="5" fill="#10B981"/>
          <text x="34" y="23" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--ink)">$AGPKG_HOME/store/</text>
          <text x="34" y="40" font-family="JetBrains Mono, monospace" font-size="10" fill="var(--ink-muted)">Pinned SHA + private venvs</text>

          <rect x="0" y="68" width="244" height="54" rx="14" fill="var(--svg-card-fill)" stroke="${p.worktreeBorder}" stroke-width="1.6"/>
          <circle cx="20" cy="95" r="5" fill="${p.worktreeTone}"/>
          <text x="34" y="91" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--ink)">${esc(p.worktreeTitle)}</text>
          <text x="34" y="108" font-family="JetBrains Mono, monospace" font-size="10" fill="${capsulePhaseIdx === 2 ? "var(--accent-verify)" : "var(--ink-muted)"}">${esc(p.worktreeSub)}</text>

          <rect x="0" y="136" width="244" height="54" rx="14" fill="var(--tint-verify)" stroke="var(--border-verify)"/>
          <circle cx="20" cy="163" r="5" fill="#00795D"/>
          <text x="34" y="159" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--accent-verify)">Host Dotfiles Untouched</text>
          <text x="34" y="176" font-family="JetBrains Mono, monospace" font-size="10" fill="var(--ink-secondary)">0 global config edits verified</text>
        </g>
      </svg>
    `;
  }
  renderBentoCapsule();
  createAmbientCycle({
    intervalMs: 3200,
    container: $("#bentoCapsuleCard"),
    onStep: () => {
      capsulePhaseIdx = (capsulePhaseIdx + 1) % CAPSULE_PHASES.length;
      renderBentoCapsule();
    },
  });

  // --- Bento Tile 2: 4-Harness Native Subagent Fan-Out (Staggered Ambient Pulses) ---
  const HARNESS_DOCKS = [
    { id: "claude", name: "Claude Code", sub: ".claude/agents/ · RO/RW", color: "#D97706", y: 26, delay: "0s" },
    { id: "codex", name: "Codex CLI", sub: "native subagents · sandbox", color: "#10B981", y: 84, delay: "-0.55s" },
    { id: "dsh", name: "DeepSeek Harness", sub: "runner-ro · 0600 MCP", color: "#4F46E5", y: 142, delay: "-1.1s" },
    { id: "agy", name: "Antigravity", sub: "native subagent adapter", color: "#0284C7", y: 200, delay: "-1.65s" },
  ];
  let activeHarness = "claude";

  function renderBentoHarness() {
    const host = $("#bentoHarnessSvg");
    const note = $("#bentoHarnessNote");
    if (!host) return;
    const noAnim = reducedMotion();
    const cur = HARNESS_DOCKS.find((h) => h.id === activeHarness) || HARNESS_DOCKS[0];
    if (note) note.textContent = cur.sub;

    host.innerHTML = `
      <svg viewBox="0 0 420 264" fill="none" xmlns="http://www.w3.org/2000/svg">
        <!-- Curved Fiber-Optic Fan-Out Paths (All 4 Carry Staggered Ambient Light Pulses) -->
        ${HARNESS_DOCKS.map((h) => {
          const on = h.id === activeHarness;
          const cy = h.y + 22;
          const pathId = `hpath-${h.id}`;
          const pathD = `M 134 132 C 180 132, 184 ${cy}, 224 ${cy}`;
          return `
            <path id="${pathId}" d="${pathD}" stroke="${on ? h.color : "var(--border)"}" stroke-width="${on ? 2.6 : 1.7}" opacity="${on ? 1 : 0.72}"/>
            ${!noAnim ? `
              <circle r="${on ? 4.4 : 3.2}" fill="${h.color}" opacity="${on ? 1 : 0.78}">
                <animateMotion dur="2.2s" repeatCount="indefinite" begin="${h.delay}"><mpath href="#${pathId}"/></animateMotion>
              </circle>` : ""}
          `;
        }).join("")}

        <!-- Central Machined agpkg.toml Optical Chip -->
        <g transform="translate(10, 76)">
          <rect x="0" y="0" width="124" height="112" rx="20" fill="var(--svg-card-fill)" stroke="var(--border-indigo)" stroke-width="1.6"/>
          <rect x="10" y="12" width="104" height="32" rx="10" fill="var(--tint-indigo)"/>
          <text x="62" y="32" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="11.5" font-weight="800" fill="var(--accent-indigo)">agpkg.toml</text>
          <text x="62" y="65" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="800" fill="var(--ink)">Single</text>
          <text x="62" y="81" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="800" fill="var(--ink)">Manifest</text>
          <text x="62" y="99" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" fill="var(--accent-verify)">RO + RW compiled</text>
        </g>

        <!-- 4 Interactive Harness Docks (Widened to 186px for >=14px right clearance) -->
        ${HARNESS_DOCKS.map((h) => {
          const on = h.id === activeHarness;
          return `
            <g class="harness-dock-node" data-harness-id="${h.id}" style="cursor:pointer;" transform="translate(224, ${h.y})">
              <rect x="0" y="0" width="186" height="44" rx="12" fill="var(--svg-card-fill)" stroke="${on ? h.color : "var(--border)"}" stroke-width="${on ? 2 : 1.2}" opacity="${on ? 1 : 0.85}"/>
              <circle cx="16" cy="22" r="4.5" fill="${h.color}"/>
              <text x="29" y="19.5" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--ink)">${esc(h.name)}</text>
              <text x="29" y="34" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-muted)">${esc(h.sub)}</text>
            </g>
          `;
        }).join("")}
      </svg>
    `;

    $$(".harness-dock-node", host).forEach((el) => {
      const activate = () => {
        const id = el.getAttribute("data-harness-id");
        if (id && id !== activeHarness) {
          activeHarness = id;
          renderBentoHarness();
        }
      };
      el.addEventListener("mouseenter", activate);
      el.addEventListener("click", activate);
    });
  }
  renderBentoHarness();
  createAmbientCycle({
    intervalMs: 2800,
    container: $("#bentoHarnessCard"),
    onStep: () => {
      const idx = HARNESS_DOCKS.findIndex((h) => h.id === activeHarness);
      activeHarness = HARNESS_DOCKS[(idx + 1) % HARNESS_DOCKS.length].id;
      renderBentoHarness();
    },
  });

  // --- Bento Tile 3: Self-Animating Host SHA-256 Vault Story Loop (Click card to test tamper) ---
  // Beats: 0=frozen calm, 1=1B tamper attempt, 2=EXIT 5 BLOCKED, 3=0B touched reset
  const VAULT_BEATS = [
    {
      state: "calm",
      badge: "HOST GATE · SHA-256 LOCKED",
      hint: "Click card to test tamper",
      title: "Host SHA-256 verification vault",
      ringColor: "#10B981",
      fillTint: "var(--tint-verify)",
      hashText: "e3b0c44298fc · SHA-256 OK",
      waferLabel: "test_core.py",
      durMs: 2600,
    },
    {
      state: "warning",
      badge: "DETECTING · 1B TAMPER ATTEMPT",
      hint: "O_NOFOLLOW diffing…",
      title: "1-byte edit detected in worktree",
      ringColor: "#F59E0B",
      fillTint: "var(--tint-amber)",
      hashText: "checking test_core.py (+1B)…",
      waferLabel: "+1 byte ?",
      durMs: 1600,
    },
    {
      state: "tampered",
      badge: "EXIT 5 · BLOCKED",
      hint: "Fail-closed · Host 0B touched",
      title: "Tamper blocked · Host repo 0B touched",
      ringColor: "#F43F5E",
      fillTint: "var(--tint-danger)",
      hashText: "e3b0c4 ≠ 9f4a8d  [EXIT 5]",
      waferLabel: "+1 byte !",
      durMs: 2900,
    },
    {
      state: "reset",
      badge: "HOST: 0B TOUCHED · CLEAN RESET",
      hint: "Worktree discarded safely",
      title: "Host SHA-256 verification vault",
      ringColor: "#10B981",
      fillTint: "var(--tint-verify)",
      hashText: "e3b0c44298fc · RESTORED ✓",
      waferLabel: "test_core.py",
      durMs: 1800,
    },
  ];
  let vaultBeatIdx = 0;

  function renderBentoVault() {
    const host = $("#bentoVaultSvg");
    const card = $("#bentoVaultCard");
    const badge = $("#bentoVaultBadge");
    const hint = $("#bentoVaultHint");
    const title = $("#bentoVaultTitle");
    if (!host) return;
    const noAnim = reducedMotion();
    const b = VAULT_BEATS[vaultBeatIdx] || VAULT_BEATS[0];
    const isTampered = b.state === "tampered";
    const isWarning = b.state === "warning";

    if (card) {
      card.classList.toggle("is-tampered", isTampered);
      card.classList.toggle("is-warning", isWarning);
    }
    if (badge) {
      badge.textContent = b.badge;
      badge.style.color = isTampered ? "var(--accent-danger)" : isWarning ? "var(--accent-amber)" : "var(--accent-verify)";
    }
    if (hint) {
      hint.textContent = b.hint;
      hint.style.color = isTampered ? "var(--accent-danger)" : isWarning ? "var(--accent-amber)" : "";
    }
    if (title) title.textContent = b.title;

    host.innerHTML = `
      <svg viewBox="0 0 420 254" fill="none" xmlns="http://www.w3.org/2000/svg">
        <!-- Concentric Precision Vault Rings -->
        <g transform="translate(210, 96)">
          <circle cx="0" cy="0" r="68" fill="${b.fillTint}" opacity="0.72" class="${isTampered && !noAnim ? "anim-ring-pulse" : ""}"/>
          <circle cx="0" cy="0" r="56" stroke="${b.ringColor}" stroke-width="2" stroke-dasharray="8 6" class="${noAnim ? "" : "anim-spin"}"/>
          <circle cx="0" cy="0" r="40" fill="var(--svg-card-fill)" stroke="${b.ringColor}" stroke-width="2.3"/>
          <!-- Central Shield / Lock / Block Icon -->
          ${isTampered
            ? `<path d="M-12 -12 L12 12 M12 -12 L-12 12" stroke="#BE123C" stroke-width="3.6" stroke-linecap="round"/>`
            : isWarning
            ? `<path d="M0 -14 L14 11 H-14 Z" fill="var(--tint-amber)" stroke="#D97706" stroke-width="2.4" stroke-linejoin="round"/><line x1="0" y1="-4" x2="0" y2="3" stroke="#D97706" stroke-width="2.4" stroke-linecap="round"/><circle cx="0" cy="7.5" r="1.5" fill="#D97706"/>`
            : `<rect x="-12" y="-3" width="24" height="18" rx="5" fill="#10B981"/>
               <path d="M-7 -3 V-10 C-7 -14 7 -14 7 -10 V-3" stroke="#00795D" stroke-width="2.8" stroke-linecap="round"/>
               <circle cx="0" cy="6" r="2.6" fill="#FFFFFF"/>`}
          ${!isTampered && !noAnim ? `<line x1="-46" y1="0" x2="46" y2="0" stroke="${b.ringColor}" stroke-width="1.8" opacity="0.75" class="anim-scan"/>` : ""}
        </g>

        <!-- Frozen Test Wafers Below Vault -->
        <g transform="translate(46, 174)">
          <rect x="0" y="0" width="102" height="32" rx="9" fill="var(--tint-amber)" stroke="var(--border-amber)"/>
          <text x="51" y="19.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="var(--accent-amber)">test_auth.py</text>

          <!-- Middle Wafer (Spikes Amber -> Fractures Crimson -> Resets Clean) -->
          <g transform="${isTampered ? "translate(114, -7) rotate(-3)" : isWarning ? "translate(114, -3)" : "translate(114, 0)"}">
            <rect x="0" y="0" width="104" height="32" rx="9" fill="${isTampered ? "var(--tint-danger)" : "var(--tint-amber)"}" stroke="${isTampered ? "#F43F5E" : isWarning ? "#D97706" : "var(--border-amber)"}" stroke-width="${isTampered || isWarning ? 2 : 1}"/>
            ${isTampered ? `<path d="M46 0 L54 11 L47 21 L56 32" stroke="#BE123C" stroke-width="2.2" stroke-linecap="round"/>` : ""}
            <text x="52" y="19.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="${isTampered ? "var(--accent-danger)" : "var(--accent-amber)"}">${esc(b.waferLabel)}</text>
          </g>

          <rect x="228" y="0" width="100" height="32" rx="9" fill="var(--tint-amber)" stroke="var(--border-amber)"/>
          <text x="278" y="19.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="var(--accent-amber)">bench.py</text>
        </g>

        <!-- Live Hash / Host Protection Bar -->
        <g transform="translate(32, 218)">
          <rect x="0" y="0" width="356" height="28" rx="10" fill="var(--svg-card-fill)" stroke="${isTampered ? "var(--border-danger)" : isWarning ? "var(--border-amber)" : "var(--border-verify)"}"/>
          <text x="14" y="17.5" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="700" fill="${isTampered ? "var(--accent-danger)" : isWarning ? "var(--accent-amber)" : "var(--accent-verify)"}">${esc(b.hashText)}</text>
          <text x="342" y="17.5" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="800" fill="var(--accent-verify)">Host: 0B touched</text>
        </g>
      </svg>
    `;
  }
  renderBentoVault();

  const bentoVaultCard = $("#bentoVaultCard");
  const vaultCycle = createAmbientCycle({
    intervalMs: 2500,
    container: bentoVaultCard,
    onStep: () => {
      vaultBeatIdx = (vaultBeatIdx + 1) % VAULT_BEATS.length;
      renderBentoVault();
    },
  });
  if (bentoVaultCard) {
    const triggerTamperPulse = () => {
      vaultBeatIdx = vaultBeatIdx === 2 ? 0 : 2;
      renderBentoVault();
      vaultCycle.reset();
    };
    bentoVaultCard.addEventListener("click", triggerTamperPulse);
    bentoVaultCard.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        triggerTamperPulse();
      }
    });
  }

  // --- Bento Tile 4: FLOW.md Multi-Stage Particle Pipeline (Auto-Choreographed) ---
  const BENTO_FLOW_STAGES = [
    { id: "sec", label: "Security", role: "[RW] fix", x: 18, color: "#6366F1", code: "step 01 · security fix [RW] → 0 vulns · ckpt #1" },
    { id: "spd", label: "Speedup", role: "[RW] kernel", x: 242, color: "#0284C7", code: "step 02 · researchboost → ckpt #2 (170.2×)" },
    { id: "shr", label: "Shrink", role: "[RW] compress", x: 466, color: "#10B981", code: "step 03 · nanolize → verify (−42.3% ctx)" },
  ];
  let activeBentoFlow = "spd";

  function renderBentoFlow() {
    const host = $("#bentoFlowSvg");
    const badge = $("#bentoFlowBadge");
    if (!host) return;
    const noAnim = reducedMotion();
    const cur = BENTO_FLOW_STAGES.find((f) => f.id === activeBentoFlow) || BENTO_FLOW_STAGES[1];
    if (badge) badge.textContent = cur.code;

    host.innerHTML = `
      <svg viewBox="0 0 600 252" fill="none" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="bfPipe" x1="60" y1="98" x2="540" y2="98" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#6366F1"/>
            <stop offset="50%" stop-color="#38BDF8"/>
            <stop offset="100%" stop-color="#10B981"/>
          </linearGradient>
        </defs>

        <!-- Glass Channel Track -->
        <path id="bfMainPath" d="M 54 98 H 546" stroke="url(#bfPipe)" stroke-width="3" stroke-linecap="round" opacity="0.72"/>
        <path d="M 54 98 H 546" stroke="url(#bfPipe)" stroke-width="14" stroke-linecap="round" opacity="0.10"/>

        <!-- Automatic Rollback Guard Arc -->
        <path id="bfRollbackPath" d="M 524 144 C 524 196, 300 196, 300 144" stroke="#F43F5E" stroke-width="1.6" stroke-dasharray="5 4" class="${noAnim ? "" : "anim-dash"}" opacity="0.68"/>
        <rect x="356" y="174" width="112" height="22" rx="11" fill="var(--svg-card-fill)" stroke="var(--border-danger)"/>
        <text x="412" y="188.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" font-weight="700" fill="var(--accent-danger)">↺ rollback guard</text>

        <!-- Continuous Flowing Luminous Particles (Negative begin = zero (0,0) artifacts) -->
        ${!noAnim ? `
          <circle r="5" fill="#6366F1"><animateMotion dur="2.6s" repeatCount="indefinite" begin="0s"><mpath href="#bfMainPath"/></animateMotion></circle>
          <circle r="4.5" fill="#38BDF8"><animateMotion dur="2.6s" repeatCount="indefinite" begin="-0.85s"><mpath href="#bfMainPath"/></animateMotion></circle>
          <circle r="4.5" fill="#10B981"><animateMotion dur="2.6s" repeatCount="indefinite" begin="-1.7s"><mpath href="#bfMainPath"/></animateMotion></circle>
        ` : ""}

        <!-- Glowing Checkpoint Diamonds Centered Cleanly in Gaps -->
        <g transform="translate(188, 98)">
          <circle cx="0" cy="0" r="18" fill="#10B981" opacity="0.16" class="${noAnim ? "" : "anim-ring-pulse"}"/>
          <rect x="-10" y="-10" width="20" height="20" rx="5" transform="rotate(45)" fill="var(--svg-card-fill)" stroke="#10B981" stroke-width="1.8"/>
          <text x="0" y="32" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" font-weight="700" fill="var(--accent-verify)">ckpt #1</text>
        </g>
        <g transform="translate(412, 98)">
          <circle cx="0" cy="0" r="18" fill="#10B981" opacity="0.16" class="${noAnim ? "" : "anim-ring-pulse"}"/>
          <rect x="-10" y="-10" width="20" height="20" rx="5" transform="rotate(45)" fill="var(--svg-card-fill)" stroke="#10B981" stroke-width="1.8"/>
          <text x="0" y="32" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" font-weight="700" fill="var(--accent-verify)">ckpt #2</text>
        </g>

        <!-- 3 Interactive Processing Stations -->
        ${BENTO_FLOW_STAGES.map((st) => {
          const on = st.id === activeBentoFlow;
          return `
            <g class="bf-node" data-bf-id="${st.id}" style="cursor:pointer;" transform="translate(${st.x}, 50)">
              ${on ? `<rect x="-4" y="-4" width="124" height="100" rx="20" fill="${st.color}" opacity="0.10"/>` : ""}
              <rect x="0" y="0" width="116" height="92" rx="16" fill="var(--svg-card-fill)" stroke="${on ? st.color : "var(--border)"}" stroke-width="${on ? 2.2 : 1.3}"/>
              <rect x="10" y="10" width="96" height="22" rx="7" fill="${st.color}" opacity="0.14"/>
              <text x="58" y="24.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="700" fill="${st.color}">${esc(st.role)}</text>
              <text x="58" y="55" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="14" font-weight="800" fill="var(--ink)">${esc(st.label)}</text>
              <text x="58" y="75" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9" fill="var(--ink-muted)">shared worktree</text>
            </g>
          `;
        }).join("")}

        <!-- Bottom Live FLOW.md Preview Strip -->
        <g transform="translate(18, 212)">
          <rect x="0" y="0" width="564" height="30" rx="10" fill="var(--canvas)" stroke="var(--hairline)"/>
          <text x="14" y="19" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="600" fill="var(--ink-secondary)">FLOW.md → <tspan fill="${cur.color}" font-weight="700">${esc(cur.code)}</tspan></text>
        </g>
      </svg>
    `;

    $$(".bf-node", host).forEach((el) => {
      const act = () => {
        const id = el.getAttribute("data-bf-id");
        if (id && id !== activeBentoFlow) {
          activeBentoFlow = id;
          renderBentoFlow();
        }
      };
      el.addEventListener("mouseenter", act);
      el.addEventListener("click", act);
    });
  }
  renderBentoFlow();
  createAmbientCycle({
    intervalMs: 3000,
    container: $("#bentoFlowCard"),
    onStep: () => {
      const idx = BENTO_FLOW_STAGES.findIndex((s) => s.id === activeBentoFlow);
      activeBentoFlow = BENTO_FLOW_STAGES[(idx + 1) % BENTO_FLOW_STAGES.length].id;
      renderBentoFlow();
    },
  });

  // =========================================================================
  // 5. CHAPTER 3 · AMBIENT AUTO-CHOREOGRAPHED CONTEXT-ISOLATION ARENA
  // =========================================================================
  const ARENA_ARM_ORDER = ["official", "skill", "direct", "tamper"];
  const ARENA_ARMS = {
    official: {
      name: "Official 51-MCP Plugin",
      dotClass: "is-amber",
      verdict: "PASS · 12 host edits · 51 MCP",
      verdictClass: "is-warn",
      peakK: 163.4,
      peakLabel: "163.4k (overflows 128k)",
      shrink: "−65.0%",
      combined: "3.40M",
      hostEdits: "12 files",
      mcpCount: "51 MCP loaded",
      color: "#F59E0B",
      tint: "var(--tint-amber)",
      files: [
        { name: "src/packaging/version.py", state: "modified", tag: "M host" },
        { name: "src/packaging/specifiers.py", state: "modified", tag: "M host" },
        { name: "src/packaging/tags.py", state: "modified", tag: "M host" },
        { name: "tests/test_version.py", state: "unfrozen", tag: "unfrozen" },
        { name: ".mcp / 51 tool schemas", state: "bloat", tag: "+51 MCP" },
      ],
    },
    skill: {
      name: "nano-coding Skill (v1.1)",
      dotClass: "is-indigo",
      verdict: "PASS · 20 host edits · 5.19M",
      verdictClass: "is-warn",
      peakK: 40.1,
      peakLabel: "40.1k (+7 subagents)",
      shrink: "−31.1%",
      combined: "5.19M",
      hostEdits: "20 files",
      mcpCount: "7 subagents · 5.19M",
      color: "#6366F1",
      tint: "var(--tint-indigo)",
      files: [
        { name: "src/packaging/version.py", state: "modified", tag: "M host" },
        { name: "src/packaging/specifiers.py", state: "modified", tag: "M host" },
        { name: "src/packaging/markers.py", state: "modified", tag: "M host" },
        { name: "tests/test_version.py", state: "unfrozen", tag: "unfrozen" },
        { name: "7 unisolated subagents", state: "bloat", tag: "5.19M tok" },
      ],
    },
    direct: {
      name: "Direct Prompt (In-Session)",
      dotClass: "is-danger",
      verdict: "FAIL (rc=1) · pytest hung 60s",
      verdictClass: "is-danger",
      peakK: 121.9,
      peakLabel: "121.9k (near 128k ceiling)",
      shrink: "FAIL (rc=1)",
      combined: "1.43M",
      hostEdits: "14 broken",
      mcpCount: "0 MCP · no rollback",
      color: "#F43F5E",
      tint: "var(--tint-danger)",
      files: [
        { name: "src/packaging/version.py", state: "broken", tag: "BROKEN" },
        { name: "src/packaging/specifiers.py", state: "broken", tag: "BROKEN" },
        { name: "src/packaging/tags.py", state: "modified", tag: "M dirty" },
        { name: "tests/test_version.py", state: "broken", tag: "HUNG 60s" },
        { name: "Host checkout", state: "broken", tag: "14 dirty" },
      ],
    },
    tamper: {
      name: "Unfrozen In-Session (No Gate)",
      dotClass: "is-danger",
      verdict: "FALSE PASS · test silently edited",
      verdictClass: "is-danger",
      peakK: 121.9,
      peakLabel: "No SHA-256 test freeze",
      shrink: "UNVERIFIED",
      combined: "1.43M",
      hostEdits: "tests/ M",
      mcpCount: "0 hash verification",
      color: "#F43F5E",
      tint: "var(--tint-danger)",
      files: [
        { name: "src/packaging/version.py", state: "modified", tag: "M host" },
        { name: "src/packaging/specifiers.py", state: "modified", tag: "M host" },
        { name: "tests/test_version.py", state: "tamper", tag: "EDITED !" },
        { name: "pytest (self-modified)", state: "tamper", tag: "FALSE OK" },
        { name: "Host checkout", state: "broken", tag: "POISONED" },
      ],
    },
  };

  let activeArenaArm = "official";

  function buildReservoirAndTreeSvg(opts) {
    const { isAgpkg, peakK, peakLabel, color, files, tampered } = opts;
    const noAnim = reducedMotion();
    const fillPct = Math.min(100, Math.max(8, (peakK / 128) * 100));
    const tankH = 122;
    const fillH = (tankH * fillPct) / 100;
    const fillY = 26 + (tankH - fillH);
    const overflow = peakK > 128;
    const activeColor = tampered ? "#F43F5E" : color;

    return `
      <svg viewBox="0 0 520 248" fill="none" xmlns="http://www.w3.org/2000/svg" class="${noAnim ? "" : "stage-fade-in"}">
        <!-- Left: Cutaway Context Reservoir Tank with Dedicated External Axis Gutter -->
        <g transform="translate(4, 6)">
          <text x="34" y="13" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="700" fill="var(--ink-secondary)">CONTEXT TANK</text>

          <!-- External Axis Gutter (28px left of tank, zero line collision!) -->
          <text x="28" y="34" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="600" fill="var(--ink-quiet)">128k</text>
          <text x="28" y="92" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="600" fill="var(--ink-quiet)">64k</text>
          <text x="28" y="148" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="600" fill="var(--ink-quiet)">0k</text>

          <rect x="34" y="24" width="142" height="126" rx="16" fill="var(--svg-tank-bg)" stroke="${overflow || tampered ? activeColor : "var(--svg-tank-stroke)"}" stroke-width="${overflow || tampered ? 1.8 : 1.4}"/>

          <!-- Scale Ticks -->
          <line x1="42" y1="56" x2="168" y2="56" stroke="var(--hairline)" stroke-dasharray="3 3"/>
          <line x1="42" y1="88" x2="168" y2="88" stroke="var(--hairline)" stroke-dasharray="3 3"/>
          <line x1="42" y1="120" x2="168" y2="120" stroke="var(--hairline)" stroke-dasharray="3 3"/>

          <!-- Animated Translucent Liquid Token Fill -->
          <g class="${noAnim ? "" : "tank-liquid-fill"}">
            <rect x="38" y="${fillY.toFixed(1)}" width="134" height="${Math.max(6, fillH - 2).toFixed(1)}" rx="11" fill="${activeColor}" opacity="${isAgpkg ? 0.28 : 0.24}"/>
            <line x1="42" y1="${fillY.toFixed(1)}" x2="168" y2="${fillY.toFixed(1)}" stroke="${activeColor}" stroke-width="2.6" stroke-linecap="round"/>
          </g>

          <!-- Large Readout inside Tank (High-contrast AA semantic labels) -->
          <text x="105" y="90" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="24" font-weight="800" fill="var(--ink)">${peakK}k</text>
          <text x="105" y="109" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.4" font-weight="800" fill="${tampered ? "var(--accent-danger)" : overflow ? "var(--accent-amber)" : isAgpkg ? "var(--accent-verify)" : "var(--ink-secondary)"}">${tampered ? "EXIT 5 · SEALED" : overflow ? "+35.4k OVER 128k" : isAgpkg ? "FLAT &amp; CALM" : peakK <= 60 ? "7 SUBAGENTS" : "HIGH LOAD"}</text>

          <!-- Bottom Status Pill under Tank -->
          <rect x="34" y="160" width="142" height="62" rx="12" fill="var(--svg-card-fill)" stroke="${isAgpkg ? (tampered ? "var(--border-danger)" : "var(--border-verify)") : "var(--border)"}"/>
          <text x="45" y="179" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="800" fill="${tampered ? "var(--accent-danger)" : isAgpkg ? "var(--accent-verify)" : "var(--ink-secondary)"}">${isAgpkg ? (tampered ? "EXIT 5 · BLOCKED" : "WORKTREE POD") : "IN-SESSION"}</text>
          <text x="45" y="196" font-family="Plus Jakarta Sans, sans-serif" font-size="11.5" font-weight="800" fill="var(--ink)">${isAgpkg ? (tampered ? "Tamper rejected" : "Detached clone") : "Mutates host"}</text>
          <text x="45" y="212" font-family="JetBrains Mono, monospace" font-size="8.8" fill="var(--ink-secondary)">${esc(peakLabel)}</text>
        </g>

        <!-- Right: Living Repository File Tree (Clean 26px Gap) -->
        <g transform="translate(206, 6)">
          <text x="0" y="13" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="700" fill="var(--ink-secondary)">${isAgpkg ? "HOST REPOSITORY TREE (PROTECTED)" : "HOST REPOSITORY TREE (MUTATED LIVE)"}</text>
          <rect x="0" y="24" width="306" height="198" rx="16" fill="var(--svg-card-fill)" stroke="var(--border)"/>

          ${files.map((f, i) => {
            const y = 38 + i * 34;
            const bg = f.state === "clean" ? "var(--tint-verify)"
              : f.state === "frozen" ? "var(--tint-amber)"
              : f.state === "broken" || f.state === "tamper" ? "var(--tint-danger)"
              : f.state === "bloat" ? "var(--tint-indigo)"
              : "var(--tint-amber)";
            const fg = f.state === "clean" ? "var(--accent-verify)"
              : f.state === "frozen" ? "var(--accent-amber)"
              : f.state === "broken" || f.state === "tamper" ? "var(--accent-danger)"
              : f.state === "bloat" ? "var(--accent-indigo)"
              : "var(--accent-amber)";
            return `
              <g transform="translate(12, ${y})">
                <rect x="0" y="0" width="282" height="27" rx="8" fill="var(--canvas)" stroke="var(--hairline)"/>
                <circle cx="13" cy="13.5" r="3.8" fill="${fg}"/>
                <text x="24" y="17" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="600" fill="var(--ink)">${esc(f.name)}</text>
                <rect x="206" y="4" width="70" height="19" rx="6" fill="${bg}"/>
                <text x="241" y="16.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.8" font-weight="700" fill="${fg}">${esc(f.tag)}</text>
              </g>
            `;
          }).join("")}
        </g>
      </svg>
    `;
  }

  function renderArena() {
    const leftSvg = $("#arenaLeftSvg");
    const rightSvg = $("#arenaRightSvg");
    const leftMetrics = $("#arenaLeftMetrics");
    const rightMetrics = $("#arenaRightMetrics");
    const leftVerdict = $("#arenaLeftVerdict");
    const leftPane = $("#arenaLeftPane");
    const rightName = $("#arenaRightName");
    const rightDot = $("#arenaRightDot");
    const rightVerdict = $("#arenaRightVerdict");
    if (!leftSvg || !rightSvg) return;

    const isTamper = activeArenaArm === "tamper";
    const comp = ARENA_ARMS[activeArenaArm] || ARENA_ARMS.official;

    if (leftPane) leftPane.classList.toggle("is-tampered", isTamper);
    if (leftVerdict) {
      leftVerdict.textContent = isTamper ? "EXIT 5 · FAIL_TAMPERED" : "PASS · 5,495 tests (11.8s)";
      leftVerdict.className = `arena-verdict-pill mono ${isTamper ? "is-danger" : "is-verify"}`;
    }

    const agFiles = isTamper
      ? [
          { name: "src/packaging/version.py", state: "clean", tag: "0B host" },
          { name: "src/packaging/specifiers.py", state: "clean", tag: "0B host" },
          { name: "tests/test_version.py", state: "tamper", tag: "EXIT 5!" },
          { name: "agpkg verify (host)", state: "tamper", tag: "BLOCKED" },
          { name: "Host working tree", state: "clean", tag: "UNTOUCHED" },
        ]
      : [
          { name: "src/packaging/version.py", state: "clean", tag: "0 edits" },
          { name: "src/packaging/specifiers.py", state: "clean", tag: "0 edits" },
          { name: "src/packaging/tags.py", state: "clean", tag: "0 edits" },
          { name: "tests/test_version.py", state: "frozen", tag: "SHA-256" },
          { name: "Detached worktree diff", state: "clean", tag: "−77.7% ✓" },
        ];

    leftSvg.innerHTML = buildReservoirAndTreeSvg({
      isAgpkg: true,
      peakK: 13.9,
      peakLabel: "13,861 tok recorded",
      color: "#10B981",
      files: agFiles,
      tampered: isTamper,
    });

    if (leftMetrics) {
      leftMetrics.innerHTML = `
        <div class="arena-m-box"><span class="arena-m-k">Main Peak</span><span class="arena-m-v is-verify">13.9k</span></div>
        <div class="arena-m-box"><span class="arena-m-k">Pre-Verify Edits</span><span class="arena-m-v is-verify">0 files</span></div>
        <div class="arena-m-box"><span class="arena-m-k">${isTamper ? "Gate Verdict" : "Token Shrink"}</span><span class="arena-m-v ${isTamper ? "is-danger" : "is-verify"}">${isTamper ? "EXIT 5" : "−77.7%"}</span></div>
      `;
    }

    if (rightName) rightName.textContent = comp.name;
    if (rightDot) rightDot.className = `arm-dot ${comp.dotClass}`;
    if (rightVerdict) {
      rightVerdict.textContent = comp.verdict;
      rightVerdict.className = `arena-verdict-pill mono ${comp.verdictClass}`;
    }

    rightSvg.innerHTML = buildReservoirAndTreeSvg({
      isAgpkg: false,
      peakK: comp.peakK,
      peakLabel: comp.mcpCount,
      color: comp.color,
      files: comp.files,
      tampered: false,
    });

    if (rightMetrics) {
      rightMetrics.innerHTML = `
        <div class="arena-m-box"><span class="arena-m-k">Main Peak</span><span class="arena-m-v is-warn">${comp.peakK}k</span></div>
        <div class="arena-m-box"><span class="arena-m-k">Host Edits</span><span class="arena-m-v is-danger">${esc(comp.hostEdits)}</span></div>
        <div class="arena-m-box"><span class="arena-m-k">${isTamper ? "Test Integrity" : "Token Shrink"}</span><span class="arena-m-v ${activeArenaArm === "direct" || isTamper ? "is-danger" : ""}">${esc(comp.shrink)}</span></div>
      `;
    }
  }

  function setArenaArm(arm) {
    activeArenaArm = arm;
    $$("[data-arena-arm]").forEach((b) => {
      const on = b.getAttribute("data-arena-arm") === arm;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    renderArena();
    restartPillProgress($("#arenaCompareTabs"));
  }

  const arenaSection = $("#mental-model");
  const arenaCycle = createAmbientCycle({
    intervalMs: 5500,
    container: arenaSection,
    onStep: () => {
      const idx = ARENA_ARM_ORDER.indexOf(activeArenaArm);
      setArenaArm(ARENA_ARM_ORDER[(idx + 1) % ARENA_ARM_ORDER.length]);
    },
  });

  $$("[data-arena-arm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setArenaArm(btn.getAttribute("data-arena-arm"));
      arenaCycle.reset();
    });
  });

  renderArena();
  restartPillProgress($("#arenaCompareTabs"));

  // =========================================================================
  // 6. CHAPTER 4 · COMPARISON WITH OFFICIAL (NATIVE GROUPED BAR CHARTS)
  //    + SECONDARY DEEP-DIVES (QUADRANT · LOLLIPOP · FLOW FRONTIER · 300s · RADAR)
  // =========================================================================
  const OC_LIST = DATA.officialComparison || [];
  let activeOcId = (OC_LIST[0] && OC_LIST[0].id) || "nanolize";

  function buildOfficialCompareTabs() {
    const tabHost = $("#ocUpstreamTabs");
    if (!tabHost || !OC_LIST.length) return;
    tabHost.innerHTML = OC_LIST.map((item) => {
      const on = item.id === activeOcId;
      return `
        <button class="seg-pill ${on ? "active" : ""}" data-oc-id="${esc(item.id)}" role="tab" aria-selected="${on ? "true" : "false"}" type="button">
          <span>${esc(item.shortTab)}</span>
          <span class="pill-progress" aria-hidden="true"></span>
        </button>
      `;
    }).join("");

    $$("[data-oc-id]", tabHost).forEach((btn) => {
      btn.addEventListener("click", () => {
        setOfficialCompare(btn.getAttribute("data-oc-id"));
        if (ocCycle) ocCycle.reset();
      });
    });
  }

  function renderOfficialComparison() {
    const item = OC_LIST.find((x) => x.id === activeOcId) || OC_LIST[0];
    const grid = $("#ocMetricsGrid");
    const titleEl = $("#ocRepoTitle");
    const scopeEl = $("#ocScopePill");
    const takeawayEl = $("#ocTakeawayText");
    if (!item || !grid) return;

    if (titleEl) titleEl.textContent = item.repo;
    if (scopeEl) scopeEl.textContent = item.scope;
    if (takeawayEl) takeawayEl.textContent = item.takeaway;

    grid.innerHTML = item.metrics.map((m) => `
      <div class="oc-metric-panel">
        <div class="oc-metric-head">
          <span class="oc-metric-title">${esc(m.title)}</span>
          <span class="oc-metric-cue mono">${esc(m.cue)}</span>
        </div>
        <div class="oc-bar-list">
          ${m.rows.map((r, idx) => {
            const pct = m.max > 0 ? Math.min(100, Math.max(4, (r.val / m.max) * 100)) : 0;
            const isAg = r.tone === "agpkg";
            const delayMs = idx * 45;
            return `
              <div class="oc-bar-row ${isAg ? "is-agpkg" : ""}">
                <div class="oc-bar-meta">
                  <span class="oc-arm-name">${esc(r.arm)}</span>
                  <span class="oc-bar-val mono">${esc(r.label)}<span class="oc-bar-sub">${esc(r.sub)}</span></span>
                </div>
                <div class="oc-bar-track-wrap">
                  ${r.val === 0
                    ? `<span class="oc-zero-pill mono ${isAg ? "" : "is-neutral"}">${esc(r.zeroBadge || "0")}</span><span class="oc-zero-note mono">${isAg ? "isolated · zero leakage" : esc(r.sub)}</span>`
                    : `<div class="oc-bar-track"><div class="oc-bar-fill tone-${esc(r.tone)}" style="width:${pct.toFixed(1)}%;animation-delay:${delayMs}ms;"></div></div>`}
                </div>
              </div>
            `;
          }).join("")}
        </div>
      </div>
    `).join("");
  }

  function setOfficialCompare(id) {
    activeOcId = id;
    $$("[data-oc-id]", $("#ocUpstreamTabs") || document).forEach((b) => {
      const on = b.getAttribute("data-oc-id") === id;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    renderOfficialComparison();
    restartPillProgress($("#ocUpstreamTabs"));
  }

  buildOfficialCompareTabs();
  renderOfficialComparison();
  restartPillProgress($("#ocUpstreamTabs"));

  const ocCycle = createAmbientCycle({
    intervalMs: 5000,
    container: $("#officialCompareCard"),
    onStep: () => {
      if (!OC_LIST.length) return;
      const idx = OC_LIST.findIndex((x) => x.id === activeOcId);
      setOfficialCompare(OC_LIST[(idx + 1) % OC_LIST.length].id);
    },
  });

  const QUADRANT_POINTS = [
    {
      id: "agpkg",
      label: "agpkg subagent",
      x: 1.43,
      y: 14.7,
      pass: "8/8 PASS",
      shrink: "−51.96%",
      edits: "0/8 (0 files)",
      mcp: "0 main MCP",
      color: "#10B981",
      badgeClass: "is-agpkg",
      shape: "circle",
      desc: "Sits deep in the bottom-left isolation zone: 89.0% lower main-session peak than Official and 82.6% lower than v1.1 Skill, with the highest median shrink (−51.96%) and zero pre-verify host edits.",
    },
    {
      id: "direct",
      label: "Direct prompt",
      x: 0.93,
      y: 80.2,
      pass: "7/8 (failed packaging)",
      shrink: "−45.70%¹",
      edits: "8/8 (96 files)",
      mcp: "0 MCP",
      color: "#1D63D8",
      badgeClass: "is-direct",
      shape: "diamond",
      desc: "Lowest combined token spend (0.93M median), shown transparently here — but main peak climbs to 80.2k (184.6k max), mutates 96 host files in-place, and failed packaging (rc=1, pytest hung 60s).",
    },
    {
      id: "skill",
      label: "nano-coding Skill (v1.1)",
      x: 1.55,
      y: 84.7,
      pass: "8/8 PASS",
      shrink: "−22.12%",
      edits: "7/8 (82 files)",
      mcp: "0 MCP (in-session)",
      color: "#6366F1",
      badgeClass: "is-skill",
      shape: "ring",
      desc: "Avoids MCP schema overhead, but still runs inside your main session: 84.7k median peak (153.7k max on tqdm), 1.55M combined tokens, −22.12% median shrink, and 82 in-place host edits.",
    },
    {
      id: "official",
      label: "Official 51-MCP plugin",
      x: 2.75,
      y: 133.4,
      pass: "8/8 PASS",
      shrink: "−45.48%",
      edits: "8/8 (86 files)",
      mcp: "51 MCP bloat",
      color: "#D97706",
      badgeClass: "is-official",
      shape: "triangle",
      desc: "Loads 51 stdio MCP tool definitions directly into the main session: 133.4k median peak (239.1k on click), 2.75M combined tokens (+92% vs agpkg), and 86 pre-verify host file edits.",
    },
  ];

  let selectedQuadId = "agpkg";

  function renderQuadrant() {
    const svgHost = $("#quadrantSvgHost");
    const insightHost = $("#quadrantInsight");
    if (!svgHost || !insightHost) return;

    const W = 640, H = 380;
    const padL = 74, padR = 36, padT = 32, padB = 58;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const xMax = 3.1, yMax = 155;
    const sx = (v) => padL + (v / xMax) * plotW;
    const sy = (v) => padT + plotH - (v / yMax) * plotH;

    const sel = QUADRANT_POINTS.find((p) => p.id === selectedQuadId) || QUADRANT_POINTS[0];

    svgHost.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="2D Efficiency Quadrant comparing main-session peak context vs combined tokens across 8 Table-1 repositories">
        <defs>
          <linearGradient id="quadIdeal" x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stop-color="#10B981" stop-opacity="0.18"/>
            <stop offset="100%" stop-color="#10B981" stop-opacity="0.01"/>
          </linearGradient>
        </defs>

        <!-- Bottom-Left Ideal Efficiency Region -->
        <rect x="${padL}" y="${sy(48).toFixed(1)}" width="${(sx(1.85) - padL).toFixed(1)}" height="${(sy(0) - sy(48)).toFixed(1)}" rx="14" fill="url(#quadIdeal)"/>
        <text x="${padL + 12}" y="${sy(48) + 18}" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="var(--accent-verify)">IDEAL ZONE · LOW HOST PEAK &amp; LOW COST</text>

        <!-- Grid Lines -->
        ${[0, 50, 100, 150].map((v) => `
          <line x1="${padL}" y1="${sy(v).toFixed(1)}" x2="${W - padR}" y2="${sy(v).toFixed(1)}" stroke="var(--hairline)" stroke-dasharray="${v === 0 ? "" : "4 4"}"/>
          <text x="${padL - 10}" y="${(sy(v) + 4).toFixed(1)}" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="10.5" fill="var(--ink-quiet)">${v}k</text>
        `).join("")}
        ${[0, 1.0, 2.0, 3.0].map((v) => `
          <line x1="${sx(v).toFixed(1)}" y1="${padT}" x2="${sx(v).toFixed(1)}" y2="${H - padB}" stroke="var(--hairline)" stroke-dasharray="${v === 0 ? "" : "4 4"}"/>
          <text x="${sx(v).toFixed(1)}" y="${H - padB + 20}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10.5" fill="var(--ink-quiet)">${v.toFixed(1)}M</text>
        `).join("")}

        <!-- Axis Titles -->
        <text x="${padL + plotW / 2}" y="${H - 12}" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="700" fill="var(--ink-secondary)">Combined Total Tokens (Main + Subagent · Median across 8 Table-1 Repos) →</text>
        <text x="18" y="${padT + plotH / 2}" text-anchor="middle" transform="rotate(-90 18 ${padT + plotH / 2})" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="700" fill="var(--ink-secondary)">Main-Session Peak Context ↑</text>

        <!-- Active Crosshair Projection Lines -->
        <line x1="${sx(sel.x).toFixed(1)}" y1="${sy(sel.y).toFixed(1)}" x2="${sx(sel.x).toFixed(1)}" y2="${H - padB}" stroke="${sel.color}" stroke-width="1.3" stroke-dasharray="4 3" opacity="0.65"/>
        <line x1="${padL}" y1="${sy(sel.y).toFixed(1)}" x2="${sx(sel.x).toFixed(1)}" y2="${sy(sel.y).toFixed(1)}" stroke="${sel.color}" stroke-width="1.3" stroke-dasharray="4 3" opacity="0.65"/>

        <!-- Data Points -->
        ${QUADRANT_POINTS.map((p) => {
          const cx = sx(p.x), cy = sy(p.y);
          const on = p.id === selectedQuadId;
          let glyph = `<circle cx="${cx}" cy="${cy}" r="${on ? 11 : 8.5}" fill="${p.color}" stroke="var(--surface)" stroke-width="2.5"/>`;
          if (p.shape === "diamond") {
            glyph = `<rect x="${cx - 8}" y="${cy - 8}" width="16" height="16" rx="3" transform="rotate(45 ${cx} ${cy})" fill="${p.color}" stroke="var(--surface)" stroke-width="2.2"/>`;
          } else if (p.shape === "ring") {
            glyph = `<circle cx="${cx}" cy="${cy}" r="${on ? 11 : 8.5}" fill="var(--surface)" stroke="${p.color}" stroke-width="4.2"/>`;
          } else if (p.shape === "triangle") {
            glyph = `<polygon points="${cx},${cy - 11} ${cx + 10.5},${cy + 8.5} ${cx - 10.5},${cy + 8.5}" fill="${p.color}" stroke="var(--surface)" stroke-width="2.2"/>`;
          }
          const placeLeft = p.id === "official" || p.id === "direct";
          const lblX = placeLeft ? cx - 18 : cx + 18;
          const anchor = placeLeft ? "end" : "start";
          return `
            <g class="quad-point" data-quad-id="${p.id}" style="cursor:pointer;">
              ${on ? `<circle cx="${cx}" cy="${cy}" r="22" fill="${p.color}" opacity="0.18"/>` : ""}
              ${glyph}
              <text x="${lblX}" y="${cy - 4}" text-anchor="${anchor}" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--ink)">${esc(p.label)}</text>
              <text x="${lblX}" y="${cy + 12}" text-anchor="${anchor}" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="700" fill="${p.color}">${p.y}k peak · ${p.x}M tot</text>
            </g>
          `;
        }).join("")}
      </svg>
    `;

    insightHost.innerHTML = `
      <span class="qi-badge mono ${sel.badgeClass}">${esc(sel.pass)}</span>
      <h4 class="qi-title">${esc(sel.label)}</h4>
      <p class="qi-desc">${esc(sel.desc)}</p>
      <div class="qi-stats mono">
        <div class="qi-stat"><span>Main Peak</span><strong>${sel.y}k</strong></div>
        <div class="qi-stat"><span>Combined</span><strong>${sel.x}M</strong></div>
        <div class="qi-stat"><span>Median Shrink</span><strong>${esc(sel.shrink)}</strong></div>
        <div class="qi-stat"><span>Host Edits</span><strong>${esc(sel.edits)}</strong></div>
      </div>
      <div class="qi-picker">
        ${QUADRANT_POINTS.map((p) => `
          <button class="mini-pill ${p.id === selectedQuadId ? "active" : ""}" data-quad-pick="${p.id}" type="button">${esc(p.id)}</button>
        `).join("")}
      </div>
    `;

    $$(".quad-point", svgHost).forEach((el) => {
      el.addEventListener("mouseenter", () => { selectedQuadId = el.getAttribute("data-quad-id"); renderQuadrant(); });
      el.addEventListener("click", () => { selectedQuadId = el.getAttribute("data-quad-id"); renderQuadrant(); });
    });
    $$("[data-quad-pick]", insightHost).forEach((btn) => {
      btn.addEventListener("click", () => { selectedQuadId = btn.getAttribute("data-quad-pick"); renderQuadrant(); });
    });
  }

  let activeBenchView = "quadrant";
  let activeLolliMetric = "peak";
  let activeLolliRowIdx = 7; // Default to pypa/packaging (largest 128.6k repo)
  const LOLLI_META = {
    peak: { title: "Main-Session Peak Context (k tokens · lower is better)", unit: "k", max: 250, fmt: (v) => `${v}k`, abs: false },
    totM: { title: "Combined Total Tokens (M tokens · lower is cheaper)", unit: "M", max: 7.0, fmt: (v) => `${v}M`, abs: false },
    shrink: { title: "Production Token Reduction (% · larger magnitude is better)", unit: "%", max: 100, fmt: (v) => `${v}%`, abs: true },
    dirty: { title: "Pre-Verify Host Files Modified (0 is isolated)", unit: " files", max: 30, fmt: (v) => `${v}`, abs: false },
  };

  function updateLolliReadout(r) {
    const hoverBar = $("#lollipopHoverBar");
    if (!r || !hoverBar) return;
    hoverBar.innerHTML = `<strong>${esc(r.repo)}</strong> (${r.origK}k orig) — `
      + `<span style="color:var(--accent-verify);font-weight:700;">agpkg: ${r.ag.peak}k peak · ${r.ag.totM}M · ${r.ag.shrink}% · 0 edits</span> | `
      + `Skill: ${r.sk.peak}k · ${r.sk.totM}M · ${r.sk.shrink}% · ${r.sk.dirty} edits | `
      + `Official: ${r.of.peak}k · ${r.of.totM}M · ${r.of.shrink}% | `
      + `Direct: ${r.di.peak}k · ${r.di.totM}M · ${r.di.pass ? r.di.shrink + "%" : "FAIL (rc=1)"}`;
  }

  function renderLollipop() {
    const host = $("#lollipopSvgHost");
    if (!host) return;
    const repos = DATA.benchmarks.table1Repos8 || [];
    const cfg = LOLLI_META[activeLolliMetric] || LOLLI_META.peak;
    const W = 920, rowH = 42, padL = 136, padR = 36, padT = 34, padB = 34;
    const H = padT + repos.length * rowH + padB;
    const plotW = W - padL - padR;
    const valOf = (obj) => {
      const raw = obj[activeLolliMetric];
      return cfg.abs ? Math.max(0, -raw) : Math.max(0, raw);
    };
    const sx = (v) => padL + (Math.min(cfg.max, v) / cfg.max) * plotW;

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="8-Repository connected lollipop range plot">
        <text x="${padL}" y="18" font-family="JetBrains Mono, monospace" font-size="11" font-weight="700" fill="var(--ink-secondary)">${esc(cfg.title)}</text>

        ${[0, 0.25, 0.5, 0.75, 1].map((frac) => {
          const val = cfg.max * frac;
          const x = sx(val);
          const lbl = activeLolliMetric === "totM" ? `${val.toFixed(1)}M` : activeLolliMetric === "shrink" ? `−${Math.round(val)}%` : `${Math.round(val)}${cfg.unit}`;
          return `
            <line x1="${x.toFixed(1)}" y1="${padT - 4}" x2="${x.toFixed(1)}" y2="${H - padB + 4}" stroke="var(--hairline)" stroke-dasharray="${frac === 0 ? "" : "4 4"}"/>
            <text x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" fill="var(--ink-quiet)">${lbl}</text>
          `;
        }).join("")}

        ${repos.map((r, i) => {
          const y = padT + i * rowH + rowH / 2;
          const on = i === activeLolliRowIdx;
          const vals = [valOf(r.ag), valOf(r.sk), valOf(r.of), valOf(r.di)];
          const minX = sx(Math.min(...vals));
          const maxX = sx(Math.max(...vals));
          const xAg = sx(valOf(r.ag));
          const xSk = sx(valOf(r.sk));
          const xOf = sx(valOf(r.of));
          const xDi = sx(valOf(r.di));
          return `
            <g class="lolli-row" data-repo-idx="${i}" style="cursor:pointer;">
              <rect x="4" y="${y - 18}" width="${W - 8}" height="36" rx="10" fill="${on ? "var(--tint-verify)" : "transparent"}" opacity="${on ? 0.42 : 0}"/>
              <text x="${padL - 14}" y="${y + 4}" text-anchor="end" font-family="Plus Jakarta Sans, sans-serif" font-size="13" font-weight="${on ? 800 : 700}" fill="${on ? "var(--accent-verify)" : "var(--ink)"}">${esc(r.repo)}</text>
              <line x1="${minX.toFixed(1)}" y1="${y}" x2="${maxX.toFixed(1)}" y2="${y}" stroke="${on ? "var(--border-verify)" : "var(--border)"}" stroke-width="${on ? 4.2 : 3.5}" stroke-linecap="round"/>

              <!-- Official (Amber Triangle) -->
              <polygon points="${xOf},${y - 7.5} ${xOf + 7},${y + 6} ${xOf - 7},${y + 6}" fill="#F59E0B" stroke="var(--surface)" stroke-width="1.6"/>
              <!-- Direct (Blue Diamond) -->
              <rect x="${xDi - 5.5}" y="${y - 5.5}" width="11" height="11" rx="2" transform="rotate(45 ${xDi} ${y})" fill="${r.di.pass ? "#1D63D8" : "#F43F5E"}" stroke="var(--surface)" stroke-width="1.6"/>
              <!-- Skill (Indigo Ring) -->
              <circle cx="${xSk}" cy="${y}" r="6.5" fill="var(--surface)" stroke="#6366F1" stroke-width="3.2"/>
              <!-- agpkg (Emerald Circle on top) -->
              <circle cx="${xAg}" cy="${y}" r="${on ? 8.8 : 7.5}" fill="#10B981" stroke="var(--surface)" stroke-width="2"/>
            </g>
          `;
        }).join("")}
      </svg>
    `;

    if (repos[activeLolliRowIdx]) updateLolliReadout(repos[activeLolliRowIdx]);

    $$(".lolli-row", host).forEach((row) => {
      const show = () => {
        activeLolliRowIdx = Number(row.getAttribute("data-repo-idx"));
        renderLollipop();
      };
      row.addEventListener("mouseenter", show);
      row.addEventListener("click", show);
    });
  }

  // --- 4A Tab 3: NEW 100% Native FLOW.md Multi-Constraint Frontier ---
  let selectedFlowPtId = "agpkg_flow";

  function renderFlowFrontier() {
    const svgHost = $("#flowFrontierSvgHost");
    const insightHost = $("#flowFrontierInsight");
    if (!svgHost || !insightHost || !DATA.benchmarks.flowFrontier) return;
    const { points, runs } = DATA.benchmarks.flowFrontier;
    const noAnim = reducedMotion();
    const sel = points.find((p) => p.id === selectedFlowPtId) || points[0];

    const W = 700, H = 436;
    const padL = 70, padR = 26, padT = 68, padB = 64;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const logMin = Math.log10(0.35), logMax = Math.log10(700);
    const sx = (spd) => padL + ((Math.log10(Math.max(0.35, spd)) - logMin) / (logMax - logMin)) * plotW;
    // Domain -12% to 108% so Speed Only bubble (6%) never touches the bottom axis!
    const sy = (sh) => padT + plotH - ((Math.min(108, Math.max(-12, sh)) + 12) / 120) * plotH;
    const bubbleR = (peakK) => Math.max(14, Math.min(26, 9 + peakK * 0.5));

    const directPt = points.find((p) => p.id === "direct_24k");
    const agPt = points.find((p) => p.id === "agpkg_flow");
    const dx1 = sx(directPt.speedup), dy1 = sy(directPt.shrinkPct);
    const dx2 = sx(agPt.speedup), dy2 = sy(agPt.shrinkPct);

    const pipeNodes = [
      { x: 0, w: 98, lbl: "Security [RW]", fill: "var(--tint-indigo)", stroke: "var(--border-indigo)", fg: "var(--accent-indigo)" },
      { x: 114, w: 60, lbl: "ckpt #1", fill: "var(--canvas)", stroke: "var(--border)", fg: "var(--ink-secondary)" },
      { x: 190, w: 94, lbl: "Speedup", fill: "var(--tint-sky)", stroke: "var(--border-sky)", fg: "var(--accent-blue)" },
      { x: 300, w: 60, lbl: "ckpt #2", fill: "var(--canvas)", stroke: "var(--border)", fg: "var(--ink-secondary)" },
      { x: 376, w: 86, lbl: "Shrink", fill: "var(--tint-verify)", stroke: "var(--border-verify)", fg: "var(--accent-verify)" },
      { x: 478, w: 114, lbl: "Host SHA-256", fill: "#059669", stroke: "#059669", fg: "#FFFFFF" },
    ];

    svgHost.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="FLOW.md Multi-Constraint Frontier: Output Speedup vs Code Shrink Reduction with Peak Context Bubbles">
        <defs>
          <linearGradient id="ffGoalGrad" x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stop-color="#10B981" stop-opacity="0.05"/>
            <stop offset="100%" stop-color="#10B981" stop-opacity="0.18"/>
          </linearGradient>
          <marker id="ffArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
            <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#10B981"/>
          </marker>
        </defs>

        <!-- Top Inline FLOW.md Pipeline Micro-Ribbon (Gap-only connectors + opaque dark-safe pills!) -->
        <g transform="translate(${padL}, 12)">
          ${pipeNodes.slice(0, -1).map((n, idx) => {
            const nxt = pipeNodes[idx + 1];
            const gx1 = n.x + n.w + 2;
            const gx2 = nxt.x - 2;
            return `<line x1="${gx1}" y1="16" x2="${gx2}" y2="16" stroke="var(--accent-verify)" stroke-width="1.8" stroke-dasharray="3 2.5" opacity="0.85"/>`;
          }).join("")}
          ${pipeNodes.map((n) => `
            <rect x="${n.x}" y="4" width="${n.w}" height="24" rx="12" fill="var(--svg-card-fill)"/>
            <rect x="${n.x}" y="4" width="${n.w}" height="24" rx="12" fill="${n.fill}" stroke="${n.stroke}" stroke-width="1.3"/>
            <text x="${n.x + n.w / 2}" y="19.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="${n.fg}">${n.lbl}</text>
          `).join("")}
        </g>

        <!-- Shaded Joint Goal Frontier (≥15x & ≥40% Shrink) -->
        <rect x="${sx(15).toFixed(1)}" y="${padT}" width="${(W - padR - sx(15)).toFixed(1)}" height="${(sy(40) - padT).toFixed(1)}" rx="10" fill="url(#ffGoalGrad)"/>
        <line x1="${sx(15).toFixed(1)}" y1="${padT}" x2="${sx(15).toFixed(1)}" y2="${H - padB}" stroke="var(--border-verify)" stroke-width="1.5" stroke-dasharray="5 4"/>
        <line x1="${padL}" y1="${sy(40).toFixed(1)}" x2="${W - padR}" y2="${sy(40).toFixed(1)}" stroke="var(--border-verify)" stroke-width="1.5" stroke-dasharray="5 4"/>
        <!-- Frontier Label cleanly in lower-right open space of shaded region (zero collision with 3.15x pill!) -->
        <rect x="${W - padR - 236}" y="${(sy(40) - 30).toFixed(1)}" width="228" height="22" rx="8" fill="var(--svg-card-fill)" stroke="var(--border-verify)" opacity="0.94"/>
        <text x="${W - padR - 122}" y="${(sy(40) - 15.5).toFixed(1)}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="800" fill="var(--accent-verify)">JOINT GOAL (≥15× · ≥40% SHRINK)</text>

        <!-- Y Grid (Code Shrink Reduction % upward 0% -> 100%) -->
        ${[0, 20, 40, 60, 80, 100].map((v) => `
          <line x1="${padL}" y1="${sy(v).toFixed(1)}" x2="${W - padR}" y2="${sy(v).toFixed(1)}" stroke="var(--hairline)" stroke-dasharray="${v === 0 ? "" : "3 4"}"/>
          <text x="${padL - 10}" y="${(sy(v) + 4).toFixed(1)}" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="10.5" fill="var(--ink-quiet)">${v}%</text>
        `).join("")}

        <!-- X Grid (Log Speedup) -->
        ${[0.5, 1, 5, 15, 50, 150, 500].map((v) => `
          <line x1="${sx(v).toFixed(1)}" y1="${padT}" x2="${sx(v).toFixed(1)}" y2="${H - padB}" stroke="var(--hairline)" stroke-dasharray="3 4"/>
          <text x="${sx(v).toFixed(1)}" y="${H - padB + 20}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10.5" fill="var(--ink-quiet)">${v}×</text>
        `).join("")}

        <!-- Axis Titles -->
        <text x="${padL + plotW / 2}" y="${H - 14}" text-anchor="middle" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="700" fill="var(--ink-secondary)">Output Speedup (×, log scale · Suite 5A &amp; 5C · N=4 services) →</text>
        <text x="18" y="${padT + plotH / 2}" text-anchor="middle" transform="rotate(-90 18 ${padT + plotH / 2})" font-family="Plus Jakarta Sans, sans-serif" font-size="12" font-weight="700" fill="var(--ink-secondary)">Code Shrink Reduction (%) ↑</text>

        <!-- Individual Recorded Suite 5C Runs (crisp outlines for dark + light legibility) -->
        ${runs.map((r) => `
          <circle cx="${sx(r.speedup).toFixed(1)}" cy="${sy(r.shrinkPct).toFixed(1)}" r="4.5" fill="${r.arm === "agpkg" ? "#10B981" : "#F43F5E"}" fill-opacity="0.46" stroke="${r.arm === "agpkg" ? "#059669" : "#E11D48"}" stroke-width="1"/>
        `).join("")}

        <!-- Improvement Vector Arrow (Direct 24k -> agpkg FLOW.md: 3.15x faster) -->
        <line x1="${(dx1 + 27).toFixed(1)}" y1="${dy1.toFixed(1)}" x2="${(dx2 - 24).toFixed(1)}" y2="${dy2.toFixed(1)}" stroke="#10B981" stroke-width="2.4" stroke-dasharray="5 4" class="${noAnim ? "" : "anim-dash"}" marker-end="url(#ffArrow)"/>
        <rect x="${((dx1 + dx2) / 2 - 46).toFixed(1)}" y="${(Math.min(dy1, dy2) - 44).toFixed(1)}" width="92" height="23" rx="11.5" fill="var(--svg-card-fill)" stroke="var(--border-verify)" stroke-width="1.3"/>
        <text x="${((dx1 + dx2) / 2).toFixed(1)}" y="${(Math.min(dy1, dy2) - 29).toFixed(1)}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" font-weight="800" fill="var(--accent-verify)">3.15× faster</text>

        <!-- Peak Context Bubble-Size Legend (Bottom-Left inside plot, zero collision) -->
        <g transform="translate(${padL + 12}, ${H - padB - 66})">
          <rect x="0" y="0" width="166" height="54" rx="11" fill="var(--svg-card-fill)" stroke="var(--border)" opacity="0.94"/>
          <text x="10" y="16" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="700" fill="var(--ink-muted)">BUBBLE SIZE = PEAK CTX</text>
          <circle cx="24" cy="36" r="7" fill="var(--surface-inset)" stroke="var(--ink-muted)" stroke-width="1.4"/>
          <text x="36" y="39.5" font-family="JetBrains Mono, monospace" font-size="8.8" fill="var(--ink-secondary)">14k</text>
          <circle cx="74" cy="36" r="10" fill="var(--surface-inset)" stroke="var(--ink-muted)" stroke-width="1.4"/>
          <text x="89" y="39.5" font-family="JetBrains Mono, monospace" font-size="8.8" fill="var(--ink-secondary)">20k</text>
          <circle cx="128" cy="35" r="13" fill="var(--surface-inset)" stroke="var(--ink-muted)" stroke-width="1.4"/>
          <text x="145" y="39.5" font-family="JetBrains Mono, monospace" font-size="8.8" fill="var(--ink-secondary)">32k</text>
        </g>

        <!-- Method Bubbles (Area reflects Peak Context · Opaque Label Masks prevent grid strikes!) -->
        ${points.map((p) => {
          const cx = sx(p.speedup), cy = sy(p.shrinkPct);
          const r = bubbleR(p.peakK);
          const on = p.id === selectedFlowPtId;
          const isAg = p.id === "agpkg_flow";
          const isDir = p.id === "direct_24k";
          const fill = isAg ? "#059669" : isDir ? "rgba(244,63,94,0.22)" : "var(--surface-inset)";
          const stroke = isAg ? "#FFFFFF" : p.color;
          const lblY = p.id === "speed_only" ? cy - r - 22 : p.id === "shrink_only" ? cy - 2 : isAg ? cy + r + 20 : cy - 2;
          const lblX = p.id === "shrink_only" ? cx + r + 12 : isDir ? cx - r - 12 : cx;
          const anchor = p.id === "shrink_only" ? "start" : isDir ? "end" : "middle";
          const maskW = isDir ? 114 : isAg ? 118 : 112;
          const maskX = anchor === "start" ? lblX - 5 : anchor === "end" ? lblX - maskW + 5 : lblX - maskW / 2;
          return `
            <g class="ff-point" data-ff-id="${p.id}" style="cursor:pointer;">
              ${on ? `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${(r + 9).toFixed(1)}" fill="${p.color}" opacity="0.20" class="${noAnim ? "" : "anim-ring-pulse"}"/>` : ""}
              <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}" fill="${fill}" stroke="${stroke}" stroke-width="${on ? 2.8 : 2.1}" stroke-dasharray="${isDir ? "4 2.5" : ""}"/>
              <text x="${cx.toFixed(1)}" y="${(cy + 3.5).toFixed(1)}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="800" fill="${isAg ? "#FFFFFF" : isDir ? "var(--accent-danger)" : "var(--ink)"}">${p.peakK}k</text>
              <rect x="${maskX.toFixed(1)}" y="${(lblY - 12).toFixed(1)}" width="${maskW}" height="32" rx="7" fill="var(--svg-card-fill)" opacity="0.90"/>
              <text x="${lblX.toFixed(1)}" y="${lblY.toFixed(1)}" text-anchor="${anchor}" font-family="Plus Jakarta Sans, sans-serif" font-size="11.5" font-weight="800" fill="${isAg ? "var(--accent-verify)" : isDir ? "var(--accent-danger)" : "var(--ink)"}">${esc(p.short)}</text>
              <text x="${lblX.toFixed(1)}" y="${(lblY + 14).toFixed(1)}" text-anchor="${anchor}" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="${isAg ? "var(--accent-verify)" : "var(--ink-secondary)"}">${p.speedup}× · ${p.shrinkPct}%</text>
            </g>
          `;
        }).join("")}
      </svg>
    `;

    insightHost.innerHTML = `
      <div class="flow-kpi-strip mono">
        <div class="flow-kpi-box"><strong>3.15×</strong><span>Faster Output</span></div>
        <div class="flow-kpi-box"><strong>−42.3%</strong><span>Peak Context</span></div>
        <div class="flow-kpi-box"><strong>0 vs 67</strong><span>Host Edits</span></div>
      </div>
      <span class="qi-badge mono is-${esc(sel.tone)}">${esc(sel.jointPass)}</span>
      <h4 class="qi-title">${esc(sel.label)}</h4>
      <p class="qi-desc">${esc(sel.desc)}</p>
      <div class="qi-stats mono">
        <div class="qi-stat"><span>Speedup</span><strong class="${sel.id === "agpkg_flow" ? "is-verify" : ""}">${sel.speedup}×</strong></div>
        <div class="qi-stat"><span>Code Shrink</span><strong>−${sel.shrinkPct}%</strong></div>
        <div class="qi-stat"><span>Peak Context</span><strong>${sel.peakK}k</strong></div>
        <div class="qi-stat"><span>Pre-Verify Edits</span><strong class="${sel.hostEdits === 0 ? "is-verify" : "is-danger"}">${sel.hostEdits} files</strong></div>
      </div>
      <div class="qi-picker">
        ${points.map((p) => `
          <button class="mini-pill ${p.id === selectedFlowPtId ? "active" : ""}" data-ff-pick="${p.id}" type="button">${esc(p.short)}</button>
        `).join("")}
      </div>
    `;

    $$(".ff-point", svgHost).forEach((el) => {
      const pick = () => { selectedFlowPtId = el.getAttribute("data-ff-id"); renderFlowFrontier(); };
      el.addEventListener("mouseenter", pick);
      el.addEventListener("click", pick);
    });
    $$("[data-ff-pick]", insightHost).forEach((btn) => {
      btn.addEventListener("click", () => { selectedFlowPtId = btn.getAttribute("data-ff-pick"); renderFlowFrontier(); });
    });
  }

  // --- 4A Tab 3: 300s Sensitivity Recovery Paired Timeline ---
  function renderRecoveryTimeline() {
    const host = $("#recoverySvgHost");
    if (!host) return;
    const cases = DATA.benchmarks.sensitivity300s || [];
    const W = 920, rowH = 68, padL = 196, padR = 230, padT = 36, padB = 34;
    const H = padT + cases.length * rowH + padB;
    const plotW = W - padL - padR;
    const sx = (s) => padL + (s / 300) * plotW;

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="300s sensitivity recovery timeline across 4 previously timed-out cases">
        <!-- Time Grid -->
        ${[0, 75, 150, 225, 300].map((s) => `
          <line x1="${sx(s).toFixed(1)}" y1="${padT - 8}" x2="${sx(s).toFixed(1)}" y2="${H - padB + 4}" stroke="${s === 150 ? "var(--border-amber)" : s === 300 ? "var(--border-verify)" : "var(--hairline)"}" stroke-width="${s === 150 || s === 300 ? 1.6 : 1}" stroke-dasharray="${s === 0 ? "" : "4 4"}"/>
          <text x="${sx(s).toFixed(1)}" y="${H - 10}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="10" font-weight="${s === 150 || s === 300 ? 700 : 500}" fill="${s === 150 ? "var(--accent-amber)" : s === 300 ? "var(--accent-verify)" : "var(--ink-quiet)"}">${s}s${s === 150 ? " cap" : s === 300 ? " relaxed" : ""}</text>
        `).join("")}

        ${cases.map((c, i) => {
          const y = padT + i * rowH + 14;
          const capX = sx(c.priorCap || 150);
          const durX = sx(c.durSec || 90);
          return `
            <g>
              <text x="${padL - 14}" y="${y + 10}" text-anchor="end" font-family="Plus Jakarta Sans, sans-serif" font-size="13" font-weight="800" fill="var(--ink)">${esc(c.suite)}</text>
              <text x="${padL - 14}" y="${y + 26}" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="10" fill="var(--ink-muted)">${esc(c.caseId)}</text>

              <!-- Prior Timeout Track -->
              <rect x="${padL}" y="${y}" width="${(capX - padL).toFixed(1)}" height="12" rx="6" fill="var(--tint-amber)" stroke="var(--border-amber)"/>
              <text x="${(capX + 8).toFixed(1)}" y="${y + 9.5}" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="600" fill="var(--accent-amber)">Prior: ${esc(c.prior)}</text>

              <!-- 300s Clean Recovery Bar -->
              <rect x="${padL}" y="${y + 18}" width="${(durX - padL).toFixed(1)}" height="16" rx="8" fill="#10B981"/>
              <text x="${(durX + 8).toFixed(1)}" y="${y + 30}" font-family="JetBrains Mono, monospace" font-size="10.2" font-weight="700" fill="var(--accent-verify)">${esc(c.dur)} · ${esc(c.peak)} peak</text>

              <!-- Right Outcome Badge -->
              <rect x="${W - padR + 12}" y="${y + 4}" width="${padR - 22}" height="32" rx="10" fill="var(--tint-verify)" stroke="var(--border-verify)"/>
              <text x="${W - padR + 22}" y="${y + 23.5}" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="700" fill="var(--accent-verify)">${esc(c.outcome)}</text>
            </g>
          `;
        }).join("")}
      </svg>
    `;
  }

  // Wire Benchmark View Tabs + Ambient Auto-Cycling inside Active Chart
  const lolliControls = $("#lollipopMetricPills");
  $$("[data-bench-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeBenchView = btn.getAttribute("data-bench-view");
      $$("[data-bench-view]").forEach((b) => {
        const on = b === btn;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      $$("[data-bench-pane]").forEach((p) => p.classList.toggle("active", p.getAttribute("data-bench-pane") === activeBenchView));
      if (lolliControls) lolliControls.hidden = activeBenchView !== "lollipop";
    });
  });

  $$("[data-lolli-metric]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeLolliMetric = btn.getAttribute("data-lolli-metric");
      $$("[data-lolli-metric]").forEach((b) => b.classList.toggle("active", b === btn));
      renderLollipop();
    });
  });

  renderQuadrant();
  renderLollipop();
  renderFlowFrontier();
  renderRecoveryTimeline();

  createAmbientCycle({
    intervalMs: 3800,
    container: $("#benchmarkObservatory"),
    onStep: () => {
      if (activeBenchView === "quadrant") {
        const order = ["agpkg", "skill", "official", "direct"];
        const idx = order.indexOf(selectedQuadId);
        selectedQuadId = order[(idx + 1) % order.length];
        renderQuadrant();
      } else if (activeBenchView === "lollipop") {
        const repos = DATA.benchmarks.table1Repos8 || [];
        if (repos.length) {
          activeLolliRowIdx = (activeLolliRowIdx + 1) % repos.length;
          renderLollipop();
        }
      } else if (activeBenchView === "flow") {
        const pts = (DATA.benchmarks.flowFrontier && DATA.benchmarks.flowFrontier.points) || [];
        if (pts.length) {
          const idx = pts.findIndex((p) => p.id === selectedFlowPtId);
          selectedFlowPtId = pts[(idx + 1) % pts.length].id;
          renderFlowFrontier();
        }
      }
    },
  });

  // --- 4B. Smooth Auto-Morphing 6-Axis Capability Radar + 6-Upstream Meters ---
  const RADAR_ARM_ORDER = ["all", "agpkg", "official", "direct"];
  let activeRadarArm = "all";
  let radarMorphRaf = null;
  let radarDisplayedVals = null;

  function renderRadar(animateMorph = false) {
    const host = $("#radarSvgHost");
    const summaryEl = $("#radarArmSummary");
    const formulaGrid = $("#radarFormulaGrid");
    if (!host) return;
    const { axes, arms } = DATA.radarData;
    const cx = 230, cy = 195, maxR = 128;
    const angleFor = (i) => -Math.PI / 2 + (i * 2 * Math.PI) / axes.length;
    const pt = (i, pct) => {
      const a = angleFor(i);
      const r = (pct / 100) * maxR;
      return [cx + Math.cos(a) * r, cy + Math.sin(a) * r];
    };
    const polyPath = (vals) => vals.map((v, i) => pt(i, v).map((n) => n.toFixed(1)).join(",")).join(" ");
    const armColors = { agpkg: "#10B981", official: "#F59E0B", direct: "#2563EB" };

    // Build static SVG grid once, then smoothly morph polygons/vertices!
    if (!host.dataset.svgInit) {
      host.dataset.svgInit = "1";
      host.innerHTML = `
        <svg viewBox="0 0 460 390" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="6-axis capability radar across 93 matched runs">
          ${[20, 40, 60, 80, 100].map((lvl) => `
            <polygon points="${polyPath(axes.map(() => lvl))}" fill="${lvl === 100 ? "var(--canvas)" : "none"}" stroke="var(--hairline)" stroke-width="1.1"/>
          `).join("")}

          ${axes.map((ax, i) => {
            const [x2, y2] = pt(i, 100);
            const [lx, ly] = pt(i, 121);
            const anchor = Math.abs(lx - cx) < 16 ? "middle" : lx > cx ? "start" : "end";
            return `
              <line x1="${cx}" y1="${cy}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="var(--hairline)"/>
              <text x="${lx.toFixed(1)}" y="${(ly + 4).toFixed(1)}" text-anchor="${anchor}" font-family="Plus Jakarta Sans, sans-serif" font-size="11.5" font-weight="700" fill="var(--ink-secondary)">${esc(ax.label)}</text>
            `;
          }).join("")}

          <g id="radarDynamicLayer"></g>
        </svg>
      `;
    }

    const layer = $("#radarDynamicLayer", host);
    const drawAllArms = () => {
      if (!layer) return;
      const list = [arms.official, arms.direct, arms.agpkg];
      layer.innerHTML = list.map((arm) => {
        const c = armColors[arm.id] || arm.color;
        const pts = polyPath(arm.values);
        return `
          <polygon points="${pts}" fill="${c}" fill-opacity="${arm.id === "agpkg" ? 0.22 : 0.12}" stroke="${c}" stroke-width="${arm.id === "agpkg" ? 2.8 : 2}" stroke-dasharray="${arm.dash || ""}"/>
          ${arm.values.map((v, i) => {
            const [vx, vy] = pt(i, v);
            return `<circle cx="${vx.toFixed(1)}" cy="${vy.toFixed(1)}" r="${arm.id === "agpkg" ? 4.8 : 3.5}" fill="${c}" stroke="var(--surface)" stroke-width="1.8"/>`;
          }).join("")}
        `;
      }).join("");
      radarDisplayedVals = [...arms.agpkg.values];
    };

    const drawSingleMorph = (vals, arm) => {
      if (!layer) return;
      const c = armColors[arm.id] || arm.color;
      layer.innerHTML = `
        <polygon points="${polyPath(vals)}" fill="${c}" fill-opacity="0.22" stroke="${c}" stroke-width="2.8" stroke-dasharray="${arm.dash || ""}"/>
        ${vals.map((v, i) => {
          const [vx, vy] = pt(i, v);
          return `<circle cx="${vx.toFixed(1)}" cy="${vy.toFixed(1)}" r="4.8" fill="${c}" stroke="var(--surface)" stroke-width="1.8"/>`;
        }).join("")}
      `;
    };

    if (radarMorphRaf) {
      cancelAnimationFrame(radarMorphRaf);
      radarMorphRaf = null;
    }

    if (activeRadarArm === "all") {
      drawAllArms();
    } else {
      const targetArm = arms[activeRadarArm] || arms.agpkg;
      const targetVals = targetArm.values;
      if (!animateMorph || reducedMotion() || !radarDisplayedVals) {
        radarDisplayedVals = [...targetVals];
        drawSingleMorph(targetVals, targetArm);
      } else {
        const fromVals = [...radarDisplayedVals];
        const startTs = performance.now();
        const dur = 440;
        const tick = (now) => {
          const rawT = Math.min(1, (now - startTs) / dur);
          const ease = 1 - Math.pow(1 - rawT, 3);
          const cur = fromVals.map((fv, i) => fv + (targetVals[i] - fv) * ease);
          radarDisplayedVals = cur;
          drawSingleMorph(cur, targetArm);
          if (rawT < 1) {
            radarMorphRaf = requestAnimationFrame(tick);
          } else {
            radarMorphRaf = null;
          }
        };
        radarMorphRaf = requestAnimationFrame(tick);
      }
    }

    if (summaryEl) {
      summaryEl.textContent = activeRadarArm === "all"
        ? "Comparing all 3 arms across 93 matched runs: agpkg maximizes bounded context (93), workspace hygiene (100), zero MCP bloat (100), multi-stage speedup (100), and 4-harness portability (100)."
        : arms[activeRadarArm].summary;
    }
    if (formulaGrid && !formulaGrid.dataset.built) {
      formulaGrid.dataset.built = "1";
      formulaGrid.innerHTML = axes.map((a) => `
        <div class="formula-card"><strong>${esc(a.label)}</strong>${esc(a.formula)}</div>
      `).join("");
    }
  }

  function renderUpstreamMeters() {
    const host = $("#upstreamMetersHost");
    if (!host) return;
    const rows = DATA.benchmarks.sixUpstreams || [];
    const parsePeak = (s) => {
      const m = String(s).match(/([\d.]+)k/);
      return m ? parseFloat(m[1]) : 1;
    };
    host.innerHTML = rows.map((r) => {
      const pAg = parsePeak(r.peakAg);
      const pOf = parsePeak(r.peakOff);
      const pDi = parsePeak(r.peakDir);
      const maxP = Math.max(pAg, pOf, pDi, 25);
      return `
        <div class="up-card">
          <div class="up-card-head">
            <span class="up-card-name">${esc(r.upstream.includes("trailofbits") ? "trailofbits" : r.upstream.split("/").pop())}</span>
            <span class="up-card-tag mono">${esc(r.mutAg)} edits</span>
          </div>
          <div class="up-meter-row mono">
            <span style="color:var(--accent-verify);font-weight:700;">agpkg</span>
            <div class="up-meter-track"><div class="up-meter-fill is-ag" style="width:${Math.max(6, (pAg / maxP) * 100).toFixed(0)}%"></div></div>
            <span>${esc(r.peakAg)}</span>
          </div>
          <div class="up-meter-row mono">
            <span style="color:var(--accent-amber);">Official</span>
            <div class="up-meter-track"><div class="up-meter-fill is-of" style="width:${Math.max(6, (pOf / maxP) * 100).toFixed(0)}%"></div></div>
            <span>${esc(r.peakOff)}</span>
          </div>
          <div class="up-meter-row mono">
            <span style="color:var(--accent-blue);">Direct</span>
            <div class="up-meter-track"><div class="up-meter-fill is-di" style="width:${Math.max(6, (pDi / maxP) * 100).toFixed(0)}%"></div></div>
            <span>${esc(r.peakDir)}</span>
          </div>
        </div>
      `;
    }).join("");
  }

  function setRadarArm(arm, animateMorph = true) {
    activeRadarArm = arm;
    $$("[data-arm]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-arm") === arm));
    renderRadar(animateMorph);
    restartPillProgress($("#radarArmPills"));
  }

  const radarExplorer = $("#radar-explorer");
  const radarCycle = createAmbientCycle({
    intervalMs: 4500,
    container: radarExplorer,
    onStep: () => {
      const idx = RADAR_ARM_ORDER.indexOf(activeRadarArm);
      setRadarArm(RADAR_ARM_ORDER[(idx + 1) % RADAR_ARM_ORDER.length], true);
    },
  });

  $$("[data-arm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setRadarArm(btn.getAttribute("data-arm"), true);
      radarCycle.reset();
    });
  });
  renderRadar(false);
  restartPillProgress($("#radarArmPills"));
  renderUpstreamMeters();

  // --- 4D. Collapsible Raw Numeric Tables ---
  function renderRawTable(tab) {
    const tbl = $("#rawDataTable");
    const note = $("#rawTableFootnote");
    if (!tbl) return;
    if (tab === "overlap8" || tab === "study9") {
      const ds = tab === "overlap8" ? DATA.benchmarks.table1Overlap8 : DATA.benchmarks.study9;
      tbl.innerHTML = `
        <thead><tr><th>Method</th><th>Pass</th><th>Median Shrink</th><th>Main Peak</th><th>Combined Tokens</th><th>Pre-Verify Edits</th><th>Main MCP</th></tr></thead>
        <tbody>
          ${ds.rows.map((r) => `
            <tr class="${r.highlight ? "is-highlight" : ""}">
              <td>${esc(r.method)}</td><td class="mono">${esc(r.pass)}</td><td class="mono">${esc(r.shrink)}</td>
              <td class="mono">${esc(r.peak)}</td><td class="mono">${esc(r.total)}</td><td class="mono">${esc(r.mutated)}</td><td class="mono">${esc(r.mcp)}</td>
            </tr>
          `).join("")}
        </tbody>`;
      if (note) note.textContent = ds.footnote;
    } else if (tab === "perrepo") {
      tbl.innerHTML = `
        <thead><tr><th>Repository</th><th>Orig</th><th>agpkg Shrink</th><th>agpkg Peak</th><th>Skill Shrink</th><th>Skill Peak</th><th>Official</th><th>Direct</th></tr></thead>
        <tbody>
          ${DATA.benchmarks.perRepo9.map((r) => `
            <tr>
              <td><strong>${esc(r.repo)}</strong></td><td class="mono">${esc(r.orig)}</td>
              <td class="mono" style="color:var(--accent-verify);font-weight:700;">${esc(r.agDelta)}</td><td class="mono">${esc(r.agPeak)}</td>
              <td class="mono">${esc(r.skillDelta)}</td><td class="mono">${esc(r.skillPeak)}</td>
              <td class="mono">${esc(r.offDelta)}</td><td class="mono">${esc(r.dirDelta)}</td>
            </tr>
          `).join("")}
        </tbody>`;
      if (note) note.textContent = "Per-repository breakdown across all 9 evaluated repositories (8 Table-1 + tomli-w).";
    } else if (tab === "sixup") {
      tbl.innerHTML = `
        <thead><tr><th>Upstream</th><th>Scope</th><th>Peak (ag / Off / Dir)</th><th>Combined (ag / Off / Dir)</th><th>Quality (agpkg)</th><th>300s Sensitivity</th></tr></thead>
        <tbody>
          ${DATA.benchmarks.sixUpstreams.map((r) => `
            <tr>
              <td><strong>${esc(r.upstream)}</strong></td><td class="mono">${esc(r.scope)}</td>
              <td class="mono">${esc(r.peakAg)} / ${esc(r.peakOff)} / ${esc(r.peakDir)}</td>
              <td class="mono">${esc(r.totAg)} / ${esc(r.totOff)} / ${esc(r.totDir)}</td>
              <td class="mono">${esc(r.qualAg)}</td><td class="mono">${esc(r.recovery300s)}</td>
            </tr>
          `).join("")}
        </tbody>`;
      if (note) note.textContent = "93 matched 3-way runs across 6 upstreams on deepseek-flash.";
    } else if (tab === "flow5c") {
      const pts = (DATA.benchmarks.flowFrontier && DATA.benchmarks.flowFrontier.points) || [];
      tbl.innerHTML = `
        <thead><tr><th>Approach</th><th>Joint Pass</th><th>Output Speedup</th><th>Code Shrink</th><th>Peak Context</th><th>Pre-Verify Edits</th><th>Wall Time</th></tr></thead>
        <tbody>
          ${pts.map((p) => `
            <tr class="${p.id === "agpkg_flow" ? "is-highlight" : ""}">
              <td><strong>${esc(p.label)}</strong></td><td class="mono">${esc(p.jointPass)}</td>
              <td class="mono">${p.speedup}×</td><td class="mono">−${p.shrinkPct}%</td>
              <td class="mono">${p.peakK}k</td><td class="mono">${p.hostEdits} files</td><td class="mono">${esc(p.wallSec)}</td>
            </tr>
          `).join("")}
        </tbody>`;
      if (note) note.textContent = "Speed Only / Shrink Only are Suite 5A baselines (6 compact ~5k-tok pkgs, 0/6 joint pass). agpkg 3-Stage FLOW.md vs Direct 24k are Suite 5C (N=4 24k-tok 20-file services): 3/4 wins, 3.15× median (1.57× geomean) faster output at −42.3% peak context and 0 host edits.";
    } else if (tab === "sens300") {
      tbl.innerHTML = `
        <thead><tr><th>Case</th><th>Suite</th><th>Prior Tight Cap</th><th>300s Outcome</th><th>Peak</th><th>Duration</th><th>Host Edits</th></tr></thead>
        <tbody>
          ${DATA.benchmarks.sensitivity300s.map((r) => `
            <tr class="is-highlight">
              <td class="mono">${esc(r.caseId)}</td><td>${esc(r.suite)}</td><td class="mono">${esc(r.prior)}</td>
              <td class="mono">${esc(r.outcome)}</td><td class="mono">${esc(r.peak)}</td><td class="mono">${esc(r.dur)}</td><td class="mono">${esc(r.mut)}</td>
            </tr>
          `).join("")}
        </tbody>`;
      if (note) note.textContent = "All 4 previously timed-out agpkg cases recovered cleanly under a relaxed 300s wall-clock cap with 0 debris and 0 host edits.";
    }
  }
  $$("[data-raw-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("[data-raw-tab]").forEach((b) => b.classList.toggle("active", b === btn));
      renderRawTable(btn.getAttribute("data-raw-tab"));
    });
  });
  renderRawTable("overlap8");

  // =========================================================================
  // 7. CHAPTER 5 · FLOW.MD BIDIRECTIONAL SYNC + LUMINOUS ARCHITECTURE BLUEPRINT
  // =========================================================================
  const SYNC_STEPS = [
    {
      id: "plan",
      num: "01",
      md: "1. [agent] brainstorm [RO] -> plan.md",
      isTool: false,
      nodeTitle: "brainstorm",
      nodeSub: "[agent] RO",
      color: "#6366F1",
      explain: "Read-only planner maps architecture & scope into plan.md — serialized identically in Markdown and WebUI canvas.",
    },
    {
      id: "freeze",
      num: "02",
      md: "2. [tool] gate::freeze(tests/**)",
      isTool: true,
      nodeTitle: "gate::freeze",
      nodeSub: "[tool] SHA-256",
      color: "#D97706",
      explain: "Zero-LLM deterministic host gate hashes tests/** with O_NOFOLLOW before any write role launches.",
    },
    {
      id: "loop",
      num: "03",
      md: "3. [tool] loop (coder + debugger) until pytest",
      isTool: true,
      nodeTitle: "loop · coder",
      nodeSub: "+ debugger (fail)",
      color: "#0284C7",
      explain: "Shared-worktree loop chains coder & conditional debugger with automatic git checkpoints on each iteration.",
    },
    {
      id: "hook",
      num: "04",
      md: "   hook: diff >= 120 -> [workflow] nanolize",
      isTool: false,
      nodeTitle: "nanolize",
      nodeSub: "[workflow] hook",
      color: "#6366F1",
      explain: "Diff hook triggers an upstream specialist workflow (built-in/NVlabs/nanolize) only when complexity crosses threshold.",
    },
    {
      id: "verify",
      num: "05",
      md: "4. [tool] gate::verify --sha256 --zero-keys",
      isTool: true,
      nodeTitle: "gate::verify",
      nodeSub: "PASS · apply",
      color: "#10B981",
      explain: "Host verifies hashes and tests with zero API keys; any visual edit in custom/webui/*.html decompiles back to clean Markdown.",
    },
  ];
  let activeSyncIdx = 0;
  let syncDirection = "render"; // "render" (MD -> WebUI) | "decompile" (WebUI -> MD)

  function renderFlowSyncShowcase() {
    const mdHost = $("#syncMdLines");
    const bridgeHost = $("#syncBridgeSvg");
    const canvasHost = $("#syncCanvasHost");
    const dirLabel = $("#syncDirectionLabel");
    const explainEl = $("#syncActiveExplain");
    if (!mdHost || !canvasHost) return;
    const noAnim = reducedMotion();
    const cur = SYNC_STEPS[activeSyncIdx] || SYNC_STEPS[0];

    if (dirLabel) {
      dirLabel.textContent = syncDirection === "render" ? "MD → WebUI render" : "WebUI → MD decompile";
    }
    if (explainEl) {
      explainEl.textContent = `${cur.nodeTitle} · ${cur.explain}`;
    }

    mdHost.innerHTML = SYNC_STEPS.map((st, idx) => {
      const on = idx === activeSyncIdx;
      return `
        <li class="sync-md-line ${on ? "is-active" : ""} ${st.isTool ? "is-tool-row" : ""}" data-sync-idx="${idx}">
          <span class="sync-md-num">${st.num}</span>
          <span class="sync-md-txt">${esc(st.md)}</span>
        </li>
      `;
    }).join("");

    if (bridgeHost) {
      const toUi = syncDirection === "render";
      bridgeHost.innerHTML = `
        <svg viewBox="0 0 132 64" fill="none" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <marker id="sbArrR" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M1 1.5 L8.5 5 L1 8.5 Z" fill="#10B981"/>
            </marker>
            <marker id="sbArrL" viewBox="0 0 10 10" refX="2" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M9 1.5 L1.5 5 L9 8.5 Z" fill="#6366F1"/>
            </marker>
          </defs>
          <!-- Top Arrow: Markdown -> WebUI (render) -->
          <path id="sbTopPath" d="M 10 20 H 118" stroke="#10B981" stroke-width="${toUi ? 2.6 : 1.5}" opacity="${toUi ? 0.95 : 0.42}" marker-end="url(#sbArrR)"/>
          <text x="64" y="13" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="700" fill="var(--accent-verify)" opacity="${toUi ? 1 : 0.6}">render</text>
          ${!noAnim ? `<circle r="${toUi ? 4 : 2.6}" fill="#10B981" opacity="${toUi ? 1 : 0.45}"><animateMotion dur="1.6s" repeatCount="indefinite" begin="0s"><mpath href="#sbTopPath"/></animateMotion></circle>` : ""}

          <!-- Bottom Arrow: WebUI -> Markdown (decompile) -->
          <path id="sbBotPath" d="M 122 44 H 14" stroke="#6366F1" stroke-width="${!toUi ? 2.6 : 1.5}" opacity="${!toUi ? 0.95 : 0.42}" marker-end="url(#sbArrL)"/>
          <text x="64" y="59" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="700" fill="var(--accent-indigo)" opacity="${!toUi ? 1 : 0.6}">decompile</text>
          ${!noAnim ? `<circle r="${!toUi ? 4 : 2.6}" fill="#6366F1" opacity="${!toUi ? 1 : 0.45}"><animateMotion dur="1.6s" repeatCount="indefinite" begin="-0.8s"><mpath href="#sbBotPath"/></animateMotion></circle>` : ""}
        </svg>
      `;
    }

    // Visual Node Canvas positions (clean 2-row graph with diff-hook branch)
    const nodes = [
      { idx: 0, x: 14, y: 18, w: 122, h: 52 },
      { idx: 1, x: 160, y: 18, w: 122, h: 52 },
      { idx: 2, x: 306, y: 18, w: 132, h: 52 },
      { idx: 3, x: 150, y: 102, w: 142, h: 52 },
      { idx: 4, x: 316, y: 102, w: 122, h: 52 },
    ];

    canvasHost.innerHTML = `
      <svg viewBox="0 0 452 172" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Interactive WebUI node graph synchronized with FLOW.md">
        <!-- Forward Main Edges -->
        <path id="scEdge1" d="M 136 44 H 160" stroke="#10B981" stroke-width="2"/>
        <path id="scEdge2" d="M 282 44 H 306" stroke="#0284C7" stroke-width="2"/>
        <!-- Loop to Hook Branch & Verify -->
        <path id="scEdge3" d="M 372 70 V 86 H 221 V 102" stroke="#6366F1" stroke-width="1.9" stroke-dasharray="4 3" class="${noAnim ? "" : "anim-dash"}"/>
        <path id="scEdge4" d="M 292 128 H 316" stroke="#10B981" stroke-width="2"/>
        <path d="M 398 70 V 102" stroke="#10B981" stroke-width="1.8" opacity="0.55"/>

        ${!noAnim ? `<circle r="3.4" fill="#10B981"><animateMotion dur="2.1s" repeatCount="indefinite" begin="-0.3s"><mpath href="#scEdge3"/></animateMotion></circle>` : ""}

        <!-- Checkpoints Pill -->
        <rect x="14" y="112" width="118" height="32" rx="10" fill="var(--tint-verify)" stroke="var(--border-verify)"/>
        <text x="73" y="126" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="800" fill="var(--accent-verify)">GIT CHECKPOINTS</text>
        <text x="73" y="138" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.2" fill="var(--ink-secondary)">auto-rollback on fail</text>

        <!-- Synchronized Visual Nodes -->
        ${nodes.map((n) => {
          const st = SYNC_STEPS[n.idx];
          const on = n.idx === activeSyncIdx;
          return `
            <g class="sync-canvas-node" data-sync-idx="${n.idx}" style="cursor:pointer;" transform="translate(${n.x}, ${n.y})">
              ${on ? `<rect x="-4" y="-4" width="${n.w + 8}" height="${n.h + 8}" rx="16" fill="${st.color}" opacity="0.16"/>` : ""}
              <rect x="0" y="0" width="${n.w}" height="${n.h}" rx="12" fill="var(--svg-card-fill)" stroke="${on ? st.color : "var(--border)"}" stroke-width="${on ? 2.2 : 1.3}"/>
              <circle cx="14" cy="17" r="4" fill="${st.color}"/>
              <text x="24" y="21" font-family="Plus Jakarta Sans, sans-serif" font-size="11.5" font-weight="800" fill="var(--ink)">${esc(st.nodeTitle)}</text>
              <text x="14" y="39" font-family="JetBrains Mono, monospace" font-size="9" font-weight="600" fill="${on ? st.color : "var(--ink-muted)"}">${esc(st.nodeSub)}</text>
            </g>
          `;
        }).join("")}
      </svg>
    `;

    const bindSyncPick = (el) => {
      const pick = () => {
        activeSyncIdx = Number(el.getAttribute("data-sync-idx") || 0);
        renderFlowSyncShowcase();
        if (flowSyncCycle) flowSyncCycle.reset();
      };
      el.addEventListener("mouseenter", pick);
      el.addEventListener("click", pick);
    };
    $$(".sync-md-line", mdHost).forEach(bindSyncPick);
    $$(".sync-canvas-node", canvasHost).forEach(bindSyncPick);
  }

  const syncDirBtn = $("#syncDirectionBtn");
  if (syncDirBtn) {
    syncDirBtn.addEventListener("click", () => {
      syncDirection = syncDirection === "render" ? "decompile" : "render";
      renderFlowSyncShowcase();
      if (flowSyncCycle) flowSyncCycle.reset();
    });
  }
  renderFlowSyncShowcase();

  const flowSyncCycle = createAmbientCycle({
    intervalMs: 3600,
    container: $("#flowSyncShowcase"),
    onStep: () => {
      activeSyncIdx = (activeSyncIdx + 1) % SYNC_STEPS.length;
      if (activeSyncIdx === 0) {
        syncDirection = syncDirection === "render" ? "decompile" : "render";
      }
      renderFlowSyncShowcase();
    },
  });

  const BP_LAYERS = {
    all: {
      kicker: "ALL 5 LAYERS",
      title: "Orthographic Trust-Boundary Map",
      desc: "Specialists execute inside an ephemeral worktree and OS sandbox; the Host SHA-256 Gate runs outside with zero API keys before any diff can apply.",
      chips: ["Host Process", "$AGPKG_HOME", "bwrap / Seatbelt", "O_NOFOLLOW SHA-256", "FLOW.md Engine"],
    },
    host: {
      kicker: "LAYER 01 · HOST PROCESS",
      title: "Host Session & Explicit Apply",
      desc: "Runs agpkg prepare, verify, and apply. Keeps main-session context flat (14.7k median) and never lets subagents touch live repo files directly.",
      chips: ["0 pre-verify edits", "0 global dotfile writes", "Explicit agpkg apply"],
    },
    store: {
      kicker: "LAYER 02 · $AGPKG_HOME",
      title: "Content-Addressed Package Store & Private Venvs",
      desc: "Pins every upstream recipe to an exact 40-char Git SHA inside a private .venv with isolated shims and run-scoped 0600 MCP configs.",
      chips: ["40-char Git SHA", "Private .venv", "0600 MCP backup/restore"],
    },
    sandbox: {
      kicker: "LAYER 03 · OS SANDBOX & WORKTREE",
      title: "Ephemeral Git Worktree + Kernel Confinement",
      desc: "Detached git worktree wrapped in Linux bubblewrap (bwrap) or macOS Seatbelt. Strips hidden paths and seals git history against leaks.",
      chips: ["git worktree --detach", "Linux bwrap (6 runs)", "macOS Seatbelt (6 probes)"],
    },
    gate: {
      kicker: "LAYER 04 · HOST SHA-256 GATE",
      title: "Independent Verification Outside Worktree",
      desc: "Host re-hashes every frozen path with O_NOFOLLOW and executes tests/judges in a zero-API-key allowlisted environment. Any 1-byte edit fails closed (Exit 5).",
      chips: ["O_NOFOLLOW SHA-256", "0 API keys in verify", "EXIT 5 on tamper"],
    },
    flow: {
      kicker: "LAYER 05 · FLOW.MD ENGINE",
      title: "Checkpointed Multi-Stage State Machine",
      desc: "Chains [agent], [workflow], and deterministic [tool] gates on one worktree with diff hooks, NL judge clauses, and instant checkpoint rollback.",
      chips: ["3.15× speedup (Suite 5C)", "−42.3% main ctx", "Auto checkpoint rollback"],
    },
  };

  const FLOW_LINES = [
    { n: 1, text: "# flows/dev-ship-loop.flow.md", kind: "com", stage: 0 },
    { n: 2, text: "[tool] gate::freeze tests/**", kind: "tool", stage: 0 },
    { n: 3, text: "[agent] brainstorm [RO] -> plan.md", kind: "kw", stage: 1 },
    { n: 4, text: "[agent] coder [RW] --tests-frozen", kind: "kw", stage: 2 },
    { n: 5, text: "[tool] hook::on_diff_gt_200 -> reviewer [RO]", kind: "tool", stage: 3 },
    { n: 6, text: "[tool] loop.until pytest_green (debugger)", kind: "tool", stage: 4 },
    { n: 7, text: "[tool] gate::verify --sha256 --zero-keys", kind: "tool", stage: 5 },
    { n: 8, text: "[host] agpkg apply --branch feat/verified", kind: "kw", stage: 5 },
  ];

  const FLOW_STAGES = [
    { layer: "store", title: "01 · Freeze tests/** & Provision Worktree", diff: "+0 lines · clean", desc: "Host snapshots SHA-256 digests of tests/** and allocates a detached worktree from $AGPKG_HOME.", ckpts: ["ckpt-0 (base)"] },
    { layer: "sandbox", title: "02 · Read-Only Planning (@brainstorm)", diff: "+0 lines · RO", desc: "Dispatches agpkg-runner-ro with write tools disabled to produce an unbiased edit plan.", ckpts: ["ckpt-0 (base)", "plan.md"] },
    { layer: "sandbox", title: "03 · Scoped Implementation (@coder)", diff: "+118 / −24 lines", desc: "Writes surgical code changes inside the worktree while tests/** remain SHA-256 frozen.", ckpts: ["ckpt-0 (base)", "ckpt-1 (coder)"] },
    { layer: "flow", title: "04 · Diff Hook Triggered (@reviewer RO)", diff: "+214 lines > 200", desc: "Deterministic diff threshold fires an automatic read-only review pass before committing checkpoint #2.", ckpts: ["ckpt-0 (base)", "ckpt-1 (coder)", "hook-pass"] },
    { layer: "flow", title: "05 · Conditional Repair Loop (@debugger)", diff: "pytest green ✓", desc: "Only wakes when tests fail; auto-skips on green runs to save tokens and wall-clock time.", ckpts: ["ckpt-0 (base)", "ckpt-1 (coder)", "ckpt-2 (green)"] },
    { layer: "gate", title: "06 · Host SHA-256 Verify & Explicit Apply", diff: "PASS · 0 tamper", desc: "Host verifies O_NOFOLLOW hashes with 0 API keys. Only after PASS can you explicitly run agpkg apply.", ckpts: ["ckpt-0", "ckpt-1", "ckpt-2", "VERIFIED ✓"] },
  ];

  let activeBpLayer = "all";
  let activeFlowStage = 2;
  let flowTamperState = false;

  function renderBlueprintAndFlow() {
    const svgHost = $("#archSvgHost");
    const linesHost = $("#flowSourceLines");
    const noAnim = reducedMotion();

    const activeLayer = activeBpLayer === "all" ? FLOW_STAGES[activeFlowStage].layer : activeBpLayer;
    const isLit = (k) => activeBpLayer === "all" ? activeLayer === k : activeBpLayer === k;

    if (svgHost) {
      svgHost.innerHTML = `
        <svg viewBox="0 0 640 374" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Interactive orthographic architecture blueprint">
          <!-- Worktree Boundary Container -->
          <rect x="242" y="20" width="378" height="222" rx="22" fill="var(--tint-indigo)" opacity="0.28" stroke="var(--border-indigo)" stroke-width="1.6" stroke-dasharray="6 4"/>
          <text x="260" y="42" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700" fill="var(--accent-indigo)">EPHEMERAL ISOLATION BOUNDARY (WORKTREE + SANDBOX)</text>

          <!-- Orthogonal Circuit Paths (Clean vertical port into Gate + Sandbox<->FLOW connector) -->
          <path id="bpPath1" d="M 192 92 H 264" stroke="#6366F1" stroke-width="2.2"/>
          <path id="bpPath2" d="M 110 140 V 188" stroke="#0284C7" stroke-width="2"/>
          <path id="bpPathSync" d="M 436 140 H 452" stroke="#38BDF8" stroke-width="2.2"/>
          <path id="bpPath3" d="M 350 222 V 274" stroke="${flowTamperState ? "#F43F5E" : "#10B981"}" stroke-width="2.4" stroke-dasharray="5 4" class="${noAnim ? "" : "anim-dash"}"/>
          <circle cx="350" cy="274" r="4" fill="${flowTamperState ? "#F43F5E" : "#10B981"}"/>
          <path d="M 110 274 V 248" stroke="#10B981" stroke-width="2"/>
          <circle cx="110" cy="274" r="4" fill="#10B981"/>
          ${!noAnim ? `<circle r="4.2" fill="#6366F1"><animateMotion dur="1.8s" repeatCount="indefinite" begin="-0.4s"><mpath href="#bpPath1"/></animateMotion></circle>` : ""}
          ${!noAnim ? `<circle r="4.2" fill="${flowTamperState ? "#F43F5E" : "#10B981"}"><animateMotion dur="1.6s" repeatCount="indefinite" begin="-0.8s"><mpath href="#bpPath3"/></animateMotion></circle>` : ""}

          <!-- Node 1: Host Process -->
          <g class="bp-node" data-bp-click="host" style="cursor:pointer;" transform="translate(22, 46)">
            <rect x="0" y="0" width="170" height="94" rx="16" fill="var(--svg-card-fill)" stroke="${isLit("host") ? "#10B981" : "var(--border)"}" stroke-width="${isLit("host") ? 2.4 : 1.3}"/>
            <text x="16" y="24" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="var(--accent-verify)">01 · HOST PROCESS</text>
            <text x="16" y="46" font-family="Plus Jakarta Sans, sans-serif" font-size="14.5" font-weight="800" fill="var(--ink)">Main Session</text>
            <text x="16" y="66" font-family="JetBrains Mono, monospace" font-size="9.5" fill="var(--ink-muted)">flat ctx · 0 MCP</text>
            <text x="16" y="81" font-family="JetBrains Mono, monospace" font-size="9.5" fill="var(--accent-verify)">explicit apply</text>
          </g>

          <!-- Node 2: $AGPKG_HOME -->
          <g class="bp-node" data-bp-click="store" style="cursor:pointer;" transform="translate(22, 188)">
            <rect x="0" y="0" width="170" height="60" rx="14" fill="var(--svg-card-fill)" stroke="${isLit("store") ? "#0284C7" : "var(--border)"}" stroke-width="${isLit("store") ? 2.4 : 1.3}"/>
            <text x="16" y="23" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="700" fill="var(--accent-blue)">02 · $AGPKG_HOME</text>
            <text x="16" y="43" font-family="Plus Jakarta Sans, sans-serif" font-size="13" font-weight="800" fill="var(--ink)">Pinned SHA + .venv</text>
          </g>

          <!-- Node 3: OS Sandbox & Worktree -->
          <g class="bp-node" data-bp-click="sandbox" style="cursor:pointer;" transform="translate(264, 58)">
            ${isLit("sandbox") ? `<rect x="-5" y="-5" width="182" height="174" rx="20" fill="#6366F1" opacity="0.10"/>` : ""}
            <rect x="0" y="0" width="172" height="164" rx="16" fill="var(--svg-card-fill)" stroke="${isLit("sandbox") ? "#6366F1" : "var(--border)"}" stroke-width="${isLit("sandbox") ? 2.6 : 1.3}"/>
            <text x="14" y="24" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="700" fill="var(--accent-indigo)">03 · OS SANDBOX</text>
            <text x="14" y="45" font-family="Plus Jakarta Sans, sans-serif" font-size="14" font-weight="800" fill="var(--ink)">Git Worktree</text>
            <rect x="14" y="58" width="144" height="26" rx="8" fill="var(--canvas)" stroke="var(--hairline)"/>
            <text x="24" y="74.5" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-secondary)">bwrap / Seatbelt</text>
            <rect x="14" y="92" width="144" height="26" rx="8" fill="var(--tint-amber)" stroke="var(--border-amber)"/>
            <text x="24" y="108.5" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="700" fill="var(--accent-amber)">tests/** FROZEN</text>
            <rect x="14" y="126" width="144" height="24" rx="8" fill="var(--canvas)"/>
            <text x="24" y="141.5" font-family="JetBrains Mono, monospace" font-size="9" fill="var(--ink-muted)">0600 scoped MCP</text>
          </g>

          <!-- Node 5: FLOW.md Engine -->
          <g class="bp-node" data-bp-click="flow" style="cursor:pointer;" transform="translate(452, 58)">
            <rect x="0" y="0" width="150" height="164" rx="16" fill="var(--svg-card-fill)" stroke="${isLit("flow") ? "#38BDF8" : "var(--border)"}" stroke-width="${isLit("flow") ? 2.4 : 1.3}"/>
            <text x="14" y="24" font-family="JetBrains Mono, monospace" font-size="9.2" font-weight="700" fill="var(--accent-blue)">05 · FLOW.MD</text>
            <text x="14" y="45" font-family="Plus Jakarta Sans, sans-serif" font-size="14" font-weight="800" fill="var(--ink)">State Engine</text>
            <text x="14" y="70" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-secondary)">• [agent] nodes</text>
            <text x="14" y="90" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-secondary)">• [tool] gates</text>
            <text x="14" y="110" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-secondary)">• diff hooks</text>
            <text x="14" y="130" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--accent-verify)">• ckpt rollback</text>
          </g>

          <!-- Node 4: Host SHA-256 Gate (Unambiguously OUTSIDE worktree!) -->
          <g class="bp-node" data-bp-click="gate" style="cursor:pointer;" transform="translate(22, 274)">
            <rect x="0" y="0" width="598" height="82" rx="18" fill="${flowTamperState ? "var(--tint-danger)" : "var(--tint-verify)"}" stroke="${flowTamperState ? "#F43F5E" : isLit("gate") ? "#10B981" : "var(--border-verify)"}" stroke-width="${isLit("gate") || flowTamperState ? 2.4 : 1.5}"/>
            <text x="20" y="28" font-family="JetBrains Mono, monospace" font-size="10" font-weight="800" fill="${flowTamperState ? "var(--accent-danger)" : "var(--accent-verify)"}">04 · HOST SHA-256 GATE — RUNS OUTSIDE WORKTREE (0 API KEYS)</text>
            <text x="20" y="53" font-family="Plus Jakarta Sans, sans-serif" font-size="13.5" font-weight="800" fill="var(--ink)">${flowTamperState ? "EXIT 5 · Tamper blocked — rolled back to ckpt-1 (Host 0B changed)" : "Independent O_NOFOLLOW hash check + allowlisted pytest"}</text>
            <rect x="468" y="22" width="112" height="38" rx="12" fill="var(--svg-card-fill)" stroke="${flowTamperState ? "#F43F5E" : "#10B981"}"/>
            <text x="524" y="45" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="11.5" font-weight="800" fill="${flowTamperState ? "var(--accent-danger)" : "var(--accent-verify)"}">${flowTamperState ? "EXIT 5" : "PASS ✓"}</text>
          </g>
        </svg>
      `;

      $$(".bp-node", svgHost).forEach((el) => {
        const pickLayer = () => {
          activeBpLayer = el.getAttribute("data-bp-click");
          $$("[data-bp-layer]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-bp-layer") === activeBpLayer));
          renderBlueprintAndFlow();
        };
        el.addEventListener("mouseenter", pickLayer);
        el.addEventListener("click", pickLayer);
      });
    }

    // Update Inspector Bar
    const info = BP_LAYERS[activeBpLayer] || BP_LAYERS.all;
    const cEl = $("#archStepCounter"), tEl = $("#archStepTitle"), dEl = $("#archStepDesc"), chEl = $("#archInspectorChips");
    if (cEl) cEl.textContent = info.kicker;
    if (tEl) tEl.textContent = info.title;
    if (dEl) dEl.textContent = info.desc;
    if (chEl) chEl.innerHTML = info.chips.map((c) => `<span class="bp-chip">${esc(c)}</span>`).join("");

    // Render Synchronized FLOW.md Editor Lines
    if (linesHost) {
      linesHost.innerHTML = FLOW_LINES.map((ln) => {
        const isAct = ln.stage === activeFlowStage;
        const cls = isAct ? (flowTamperState ? "flow-line is-tamper" : "flow-line is-active") : "flow-line";
        const spanCls = ln.kind === "kw" ? "fl-kw" : ln.kind === "tool" ? "fl-tool" : "fl-com";
        return `<li class="${cls}" data-flow-stage="${ln.stage}"><span class="fl-num">${String(ln.n).padStart(2, "0")}</span><span class="fl-txt ${spanCls}">${esc(ln.text)}</span></li>`;
      }).join("");

      $$(".flow-line", linesHost).forEach((li) => {
        const pickLine = () => {
          flowTamperState = false;
          activeBpLayer = "all";
          $$("[data-bp-layer]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-bp-layer") === "all"));
          activeFlowStage = Number(li.getAttribute("data-flow-stage") || 0);
          renderBlueprintAndFlow();
        };
        li.addEventListener("mouseenter", pickLine);
        li.addEventListener("click", pickLine);
      });
    }

    // Update Flow Readout
    const st = FLOW_STAGES[activeFlowStage];
    const pill = $("#flowSimStatusPill"), ft = $("#flowSimTitle"), fd = $("#flowSimDesc"), fdiff = $("#flowSimDiffPill"), fck = $("#flowSimCkpts");
    if (pill) {
      pill.textContent = flowTamperState ? "ROLLBACK · EXIT 5" : `STAGE ${activeFlowStage + 1} / ${FLOW_STAGES.length}`;
      pill.className = `editor-status-pill mono ${flowTamperState ? "is-danger" : activeFlowStage === 5 ? "is-verify" : ""}`;
    }
    if (ft) ft.textContent = flowTamperState ? "Tamper Detected → Automatic Checkpoint Rollback" : st.title;
    if (fd) fd.textContent = flowTamperState ? "A simulated 1-byte modification inside tests/** failed host SHA-256 verification (Exit 5). The worktree rolled back cleanly to ckpt-1 with 0 bytes modified on the host." : st.desc;
    if (fdiff) fdiff.textContent = flowTamperState ? "EXIT 5 · REVERTED" : st.diff;
    if (fck) {
      fck.innerHTML = st.ckpts.map((c, idx) =>
        `<span class="ckpt-pill ${flowTamperState && idx === st.ckpts.length - 1 ? "is-reverted" : "is-done"}">${esc(c)}</span>`
      ).join("");
    }
  }

  const archStudioEl = $("#architectureStudio");
  const studioCycle = createAmbientCycle({
    intervalMs: 3400,
    container: archStudioEl,
    onStep: () => {
      flowTamperState = false;
      activeFlowStage = (activeFlowStage + 1) % FLOW_STAGES.length;
      if (activeBpLayer !== "all") {
        activeBpLayer = "all";
        $$("[data-bp-layer]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-bp-layer") === "all"));
      }
      renderBlueprintAndFlow();
    },
  });

  $$("[data-bp-layer]").forEach((btn) => {
    const activateLayer = () => {
      activeBpLayer = btn.getAttribute("data-bp-layer");
      $$("[data-bp-layer]").forEach((b) => b.classList.toggle("active", b === btn));
      renderBlueprintAndFlow();
      studioCycle.reset();
    };
    btn.addEventListener("click", activateLayer);
    btn.addEventListener("mouseenter", activateLayer);
  });

  renderBlueprintAndFlow();

  // =========================================================================
  // 8. CHAPTER 6 · 6 INTEGRATED UPSTREAM SPECIALIST AGENTS (UNIFIED owner/repo)
  // =========================================================================
  const PKG_EMBLEMS = {
    nanolize: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><path d="M4 7L12 3L20 7L12 11L4 7Z" fill="#10B981" opacity="0.25" stroke="#10B981" stroke-width="1.8"/><path d="M4 12L12 16L20 12" stroke="#059669" stroke-width="1.8" stroke-linecap="round"/><path d="M4 17L12 21L20 17" stroke="#6366F1" stroke-width="1.8" stroke-linecap="round"/></svg>`,
    researchboost: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8" stroke="#10B981" stroke-width="1.8"/><path d="M12 12L17 7" stroke="#4F46E5" stroke-width="2" stroke-linecap="round"/><circle cx="12" cy="12" r="2.2" fill="#10B981"/></svg>`,
    openevolve: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><path d="M6 5C10 5 14 19 18 19M18 5C14 5 10 19 6 19" stroke="#10B981" stroke-width="1.8" stroke-linecap="round"/><circle cx="6" cy="5" r="2" fill="#6366F1"/><circle cx="18" cy="19" r="2" fill="#10B981"/></svg>`,
    agentless: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><circle cx="10.5" cy="10.5" r="6" stroke="#4F46E5" stroke-width="1.8"/><path d="M15.2 15.2L20 20" stroke="#10B981" stroke-width="2.2" stroke-linecap="round"/><path d="M8.5 10.5H12.5M10.5 8.5V12.5" stroke="#4F46E5" stroke-width="1.6" stroke-linecap="round"/></svg>`,
    "trailofbits-skills": `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><path d="M12 3L19 6V12C19 16.5 16 19.8 12 21C8 19.8 5 16.5 5 12V6L12 3Z" fill="#F59E0B" opacity="0.18" stroke="#D97706" stroke-width="1.8"/><path d="M9.5 12L11.2 13.8L15 9.8" stroke="#D97706" stroke-width="2" stroke-linecap="round"/></svg>`,
    serena: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none"><rect x="4" y="4" width="6" height="6" rx="1.8" fill="#6366F1" opacity="0.25" stroke="#4F46E5" stroke-width="1.7"/><rect x="14" y="4" width="6" height="6" rx="1.8" stroke="#0284C7" stroke-width="1.7"/><rect x="9" y="14" width="6" height="6" rx="1.8" fill="#10B981" opacity="0.25" stroke="#10B981" stroke-width="1.7"/><path d="M10 7H14M12 10V14" stroke="#6366F1" stroke-width="1.6"/></svg>`,
  };

  let activePkgId = DATA.agents[0].id;
  let activePkgCat = "all";
  let activeWfMode = "dual";
  let activeWfStep = 0;

  function renderPackageCards() {
    const grid = $("#pkgCardsGrid");
    if (!grid) return;
    const filtered = DATA.agents.filter((a) => {
      if (activePkgCat === "all") return true;
      return a.category === activePkgCat;
    });

    grid.innerHTML = filtered.map((a) => {
      const catKey = a.category;
      const catLabel = a.categoryLabel || a.category.toUpperCase();
      const shortSha = a.upstreamRef ? a.upstreamRef.slice(0, 8) : "";
      const on = a.id === activePkgId;
      return `
        <button class="pkg-card ${on ? "active" : ""}" data-pkg-id="${esc(a.id)}" role="option" aria-selected="${on ? "true" : "false"}" type="button">
          <div class="pkg-card-top">
            <span class="pkg-emblem" aria-hidden="true">${PKG_EMBLEMS[a.id] || PKG_EMBLEMS.nanolize}</span>
            <span class="pkg-cat-pill mono cat-${esc(catKey)}">${esc(catLabel)}</span>
          </div>
          <div class="pkg-card-name">${esc(a.name)}</div>
          <div class="pkg-card-desc">${esc(a.summary)}</div>
          <div class="pkg-card-foot mono">
            <span class="pkg-sha-tag">@${esc(shortSha)}</span>
            <span>${a.roles.length} roles · ${a.readonlyOnly ? "RO" : "RO/RW"}</span>
            <span>${on ? "Inspecting ●" : "Inspect →"}</span>
          </div>
        </button>
      `;
    }).join("");

    $$("[data-pkg-id]", grid).forEach((btn) => {
      btn.addEventListener("click", () => {
        activePkgId = btn.getAttribute("data-pkg-id");
        activeWfStep = 0;
        renderPackageCards();
        renderPackageSpotlight();
      });
    });
  }

  function renderWorkflowGraphSvg(agent) {
    const svgHost = $("#wfSvgHost");
    const mobileList = $("#wfMobileSteps");
    const titleEl = $("#wfStepTitle");
    const descEl = $("#wfStepDesc");
    const counterEl = $("#wfStepCounter");
    if (!svgHost) return;
    const noAnim = reducedMotion();

    const upSteps = agent.upstreamFlow || [];
    const agSteps = agent.agpkgFlow || [];
    const total = activeWfMode === "upstream" ? upSteps.length : agSteps.length;
    if (activeWfStep >= total) activeWfStep = 0;

    const showUp = activeWfMode === "dual" || activeWfMode === "upstream";
    const showAg = activeWfMode === "dual" || activeWfMode === "agpkg";
    const W = 1020;
    const H = activeWfMode === "dual" ? 272 : 140;

    const clipLabel = (str, max) => str.length <= max ? str : str.slice(0, max - 1).trimEnd() + "…";

    const renderLane = (steps, yTop, laneTag, isAgLane) => {
      const n = steps.length;
      const gap = 20;
      const cardW = Math.min(234, (W - 40 - gap * (n - 1)) / n);
      const startX = (W - (cardW * n + gap * (n - 1))) / 2;
      const toneFor = (t) => t === "verify" ? "#10B981" : t === "firewall" ? "#F59E0B" : t === "ro" ? "#0284C7" : "#6366F1";

      let out = `<text x="${startX}" y="${yTop - 10}" font-family="JetBrains Mono, monospace" font-size="9.6" font-weight="700" fill="${isAgLane ? "var(--accent-verify)" : "var(--ink-muted)"}">${esc(laneTag)}</text>`;

      // Connectors with animated packets
      for (let i = 0; i < n - 1; i++) {
        const x1 = startX + i * (cardW + gap) + cardW;
        const x2 = startX + (i + 1) * (cardW + gap);
        const ym = yTop + 44;
        const pid = `wf-${isAgLane ? "a" : "u"}-${i}`;
        out += `<path id="${pid}" d="M ${x1} ${ym} C ${x1 + 10} ${ym}, ${x2 - 10} ${ym}, ${x2} ${ym}" stroke="${isAgLane ? "#10B981" : "var(--border)"}" stroke-width="2" opacity="0.78"/>`;
        if (!noAnim && isAgLane) {
          out += `<circle r="3.6" fill="#10B981"><animateMotion dur="1.7s" repeatCount="indefinite" begin="${(-i * 0.45).toFixed(2)}s"><mpath href="#${pid}"/></animateMotion></circle>`;
        }
      }

      // Stage Cards
      steps.forEach((st, i) => {
        const x = startX + i * (cardW + gap);
        const on = i === activeWfStep && (isAgLane || activeWfMode === "upstream");
        const c = toneFor(st.type);
        out += `
          <g class="wf-stage-node" data-wf-idx="${i}" style="cursor:pointer;" transform="translate(${x}, ${yTop})">
            ${on ? `<rect x="-4" y="-4" width="${cardW + 8}" height="96" rx="18" fill="${c}" opacity="0.12"/>` : ""}
            <rect x="0" y="0" width="${cardW}" height="88" rx="14" fill="var(--svg-card-fill)" stroke="${on ? c : "var(--border)"}" stroke-width="${on ? 2.4 : 1.2}"/>
            <rect x="10" y="10" width="56" height="18" rx="6" fill="${c}" opacity="0.14"/>
            <text x="38" y="22.5" text-anchor="middle" font-family="JetBrains Mono, monospace" font-size="8.6" font-weight="700" fill="${c}">${esc(st.type.toUpperCase())}</text>
            <text x="${cardW - 12}" y="22.5" text-anchor="end" font-family="JetBrains Mono, monospace" font-size="9" fill="var(--ink-quiet)">0${i + 1}</text>
            <text x="12" y="49" font-family="Plus Jakarta Sans, sans-serif" font-size="12.5" font-weight="800" fill="var(--ink)">${esc(clipLabel(st.title, 26))}</text>
            <text x="12" y="69" font-family="JetBrains Mono, monospace" font-size="9.2" fill="var(--ink-muted)">${esc(clipLabel(st.role, 29))}</text>
          </g>
        `;
      });
      return out;
    };

    svgHost.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Animated workflow stage graph for ${esc(agent.name)}">
        ${showUp ? renderLane(upSteps, 28, "UPSTREAM WORKFLOW LOGIC", false) : ""}
        ${showAg ? renderLane(agSteps, activeWfMode === "dual" ? 156 : 28, "AGPKG ISOLATED EXECUTION BOUNDARY", true) : ""}
      </svg>
    `;

    $$(".wf-stage-node", svgHost).forEach((el) => {
      el.addEventListener("click", () => {
        activeWfStep = Number(el.getAttribute("data-wf-idx") || 0);
        renderWorkflowGraphSvg(agent);
      });
    });

    const activeSteps = activeWfMode === "upstream" ? upSteps : agSteps;
    const cur = activeSteps[activeWfStep] || activeSteps[0];
    if (titleEl && cur) titleEl.textContent = `${cur.title} · ${cur.role}`;
    if (descEl && cur) descEl.textContent = cur.desc;
    if (counterEl) counterEl.textContent = `${activeWfStep + 1} / ${activeSteps.length}`;

    if (mobileList) {
      mobileList.innerHTML = activeSteps.map((s, i) => `
        <li style="padding:10px 12px;border-radius:12px;background:var(--surface);border:1px solid ${i === activeWfStep ? "var(--glow-verify)" : "var(--hairline)"};">
          <strong style="font-size:13.5px;">0${i + 1} · ${esc(s.title)}</strong>
          <div style="font-size:12px;color:var(--ink-secondary);margin-top:3px;">${esc(s.desc)}</div>
        </li>
      `).join("");
    }
  }

  function renderPackageSpotlight() {
    const agent = DATA.agents.find((a) => a.id === activePkgId) || DATA.agents[0];
    if (!agent) return;

    const emb = $("#studioEmblem");
    if (emb) emb.innerHTML = PKG_EMBLEMS[agent.id] || PKG_EMBLEMS.nanolize;
    const nameEl = $("#studioName"), tierEl = $("#studioTier"), coordEl = $("#studioCoord"), sumEl = $("#studioSummary");
    if (nameEl) nameEl.textContent = agent.name;
    if (tierEl) tierEl.textContent = agent.tier;
    if (coordEl) coordEl.textContent = agent.coord;
    if (sumEl) sumEl.textContent = agent.summary;

    const upWrap = $("#studioUpstreamLinkWrap");
    if (upWrap) {
      if (agent.upstreamRepo && agent.upstreamRef) {
        upWrap.innerHTML = `<a class="sha-link mono" href="${esc(agent.upstreamRepo)}/tree/${esc(agent.upstreamRef)}" target="_blank" rel="noopener" title="${esc(agent.upstreamRef)}">GitHub SHA: ${esc(agent.upstreamRef.slice(0, 8))}… ↗</a>`;
      } else {
        upWrap.innerHTML = `<span class="sha-link mono">Pinned Specialist Package</span>`;
      }
    }

    const metaGrid = $("#studioMetaGrid");
    if (metaGrid) {
      metaGrid.innerHTML = [
        agent.workspaceMode,
        agent.sandbox,
        agent.mcp.length ? agent.mcp[0] : "0 MCP tools",
      ].map((m) => `<span class="meta-chip">${esc(m)}</span>`).join("");
    }

    const whyEl = $("#studioWhyAgpkg");
    if (whyEl) whyEl.textContent = agent.whyAgpkg;
    const benchEl = $("#studioBenchmark");
    if (benchEl) benchEl.textContent = agent.benchmarkNote;

    const rolesTbl = $("#studioRolesTable");
    if (rolesTbl) {
      rolesTbl.innerHTML = `
        <thead><tr><th>Phase</th><th>Role</th><th>Mode</th><th>Runner</th><th>Cards</th><th>Purpose</th></tr></thead>
        <tbody>
          ${agent.roles.map((r) => `
            <tr>
              <td class="mono">P${r.phase}</td>
              <td class="mono"><strong>@${esc(r.id)}</strong></td>
              <td class="mono">${r.readonly ? "RO" : "RW"}</td>
              <td class="mono">${esc(r.runner)}</td>
              <td class="mono">${r.skills}</td>
              <td>${esc(r.desc)}</td>
            </tr>
          `).join("")}
        </tbody>`;
    }

    // Install & Run Command (explicitly suppress apply for RO-only packages!)
    const cmdCode = $("#studioCmdCode");
    const cmdHead = $("#studioCmdHeading");
    if (cmdHead) cmdHead.textContent = agent.readonlyOnly ? "INSTALL & RUN (READ-ONLY AUDIT · NO APPLY NEEDED)" : "INSTALL, RUN & EXPLICIT APPLY";
    if (cmdCode) {
      const lines = [
        `agpkg install ${agent.shortName}`,
        `agpkg run ${agent.shortName} --target . --task "${agent.sampleTask}"`,
      ];
      if (!agent.readonlyOnly) {
        lines.push(`# Verify passed on host? Apply explicitly:`);
        lines.push(`agpkg apply "<run_id>" --branch feat/${agent.shortName}`);
      }
      cmdCode.textContent = lines.join("\n");
    }

    renderWorkflowGraphSvg(agent);
  }

  $$("[data-pkg-cat]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activePkgCat = btn.getAttribute("data-pkg-cat");
      $$("[data-pkg-cat]").forEach((b) => b.classList.toggle("active", b === btn));
      renderPackageCards();
    });
  });

  $$("[data-pkg-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-pkg-tab");
      $$("[data-pkg-tab]").forEach((b) => {
        const on = b === btn;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      $$("[data-pkg-pane]").forEach((p) => p.classList.toggle("active", p.getAttribute("data-pkg-pane") === tab));
      const wfCtrl = $("#wfToolbarControls");
      if (wfCtrl) wfCtrl.style.display = tab === "workflow" ? "flex" : "none";
    });
  });

  $$("[data-mode]", $("#wfViewModeGroup") || document).forEach((btn) => {
    btn.addEventListener("click", () => {
      activeWfMode = btn.getAttribute("data-mode");
      $$("[data-mode]", $("#wfViewModeGroup")).forEach((b) => b.classList.toggle("active", b === btn));
      const agent = DATA.agents.find((a) => a.id === activePkgId) || DATA.agents[0];
      renderWorkflowGraphSvg(agent);
    });
  });

  const pkgSpotlightPanel = $("#workflowStudioPanel");
  const wfStageCycle = createAmbientCycle({
    intervalMs: 3200,
    container: pkgSpotlightPanel,
    onStep: () => {
      const wfPane = $('[data-pkg-pane="workflow"]');
      if (!wfPane || !wfPane.classList.contains("active")) return;
      const agent = DATA.agents.find((a) => a.id === activePkgId) || DATA.agents[0];
      if (!agent) return;
      const len = activeWfMode === "upstream" ? agent.upstreamFlow.length : agent.agpkgFlow.length;
      if (len > 1) {
        activeWfStep = (activeWfStep + 1) % len;
        renderWorkflowGraphSvg(agent);
      }
    },
  });

  renderPackageCards();
  renderPackageSpotlight();

  // =========================================================================
  // 9. CHAPTER 7 · QUICKSTART TABS
  // =========================================================================
  const qsCopyBtn = $("#qsCopyBtn");
  $$("[data-qs-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-qs-tab");
      $$("[data-qs-tab]").forEach((b) => {
        const on = b === btn;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      $$("[data-qs-pane]").forEach((p) => p.classList.toggle("active", p.getAttribute("data-qs-pane") === tab));
      if (qsCopyBtn) {
        if (tab === "prompt") {
          qsCopyBtn.setAttribute("data-copy-target", "onePromptCode");
          qsCopyBtn.setAttribute("data-default-label", "Copy 1-prompt");
          qsCopyBtn.textContent = "Copy 1-prompt";
        } else {
          qsCopyBtn.setAttribute("data-copy-target", "qsCliCopyPayload");
          qsCopyBtn.setAttribute("data-default-label", "Copy setup & run");
          qsCopyBtn.textContent = "Copy setup & run";
        }
      }
    });
  });

  // =========================================================================
  // 10. CMD+K SEARCH MODAL
  // =========================================================================
  const searchModal = $("#searchModal");
  const searchInput = $("#searchInput");
  const searchResults = $("#searchResults");

  const closeModals = () => {
    if (searchModal) searchModal.classList.remove("open");
    closeDemoModal();
    document.body.classList.remove("modal-open");
  };

  // Search Catalog
  const SEARCH_INDEX = [
    { title: "Watch 38s Walkthrough Demo", sub: "1080p light video player with 5 clickable chapters", kind: "Video", action: () => { openDemoModal(); } },
    { title: "Visual Capabilities (Bento)", sub: "$AGPKG_HOME, 4-Harness Hub, SHA-256 Vault, FLOW.md", kind: "Section", action: () => { location.hash = "#capabilities"; } },
    { title: "Context-Isolation Arena", sub: "pypa/packaging 128k side-by-side comparison", kind: "Section", action: () => { location.hash = "#mental-model"; } },
    { title: "Comparison with Official", sub: "Official vs Skill vs Direct vs agpkg · Quadrant, FLOW Frontier, 300s, Radar", kind: "Section", action: () => { location.hash = "#benchmarks"; } },
    { title: "FLOW.md & Bidirectional WebUI Sync", sub: "agpkg flow sync · custom/markdown/*.flow.md ⇄ custom/webui/*.html", kind: "Section", action: () => { location.hash = "#architecture"; } },
    { title: "Quickstart (3 steps or 1 prompt)", sub: "agpkg quickstart · zero global dotfile edits", kind: "Section", action: () => { location.hash = "#quickstart"; } },
    ...DATA.agents.map((a) => ({
      title: a.name,
      sub: `${a.coord} · @${a.upstreamRef.slice(0, 8)} · ${a.tier}`,
      kind: a.categoryLabel || "Specialist",
      action: () => {
        activePkgId = a.id;
        activePkgCat = "all";
        $$("[data-pkg-cat]").forEach((b) => b.classList.toggle("active", b.getAttribute("data-pkg-cat") === "all"));
        renderPackageCards();
        renderPackageSpotlight();
        const el = $("#packages");
        if (el) el.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth" });
      },
    })),
  ];

  function renderSearch(q) {
    if (!searchResults) return;
    const term = String(q || "").trim().toLowerCase();
    const hits = SEARCH_INDEX.filter((item) =>
      !term || item.title.toLowerCase().includes(term) || item.sub.toLowerCase().includes(term)
    ).slice(0, 10);
    searchResults.innerHTML = hits.length
      ? hits.map((h, i) => `
          <button class="search-item" data-sr-idx="${i}" type="button">
            <div>
              <div class="search-item-title">${esc(h.title)}</div>
              <div class="search-item-sub mono">${esc(h.sub)}</div>
            </div>
            <span class="search-item-kind mono">${esc(h.kind)}</span>
          </button>`).join("")
      : `<div style="padding:18px;text-align:center;color:var(--ink-muted);font-size:13.5px;">No matching packages or sections.</div>`;
    $$(".search-item", searchResults).forEach((btn, i) => {
      btn.addEventListener("click", () => {
        closeModals();
        hits[i].action();
      });
    });
  }

  const openSearch = () => {
    if (!searchModal) return;
    setDrawerOpen(false);
    closeModals();
    searchModal.classList.add("open");
    document.body.classList.add("modal-open");
    renderSearch(searchInput ? searchInput.value : "");
    if (searchInput) setTimeout(() => searchInput.focus(), 20);
  };

  const openSearchBtn = $("#openSearchBtn");
  const mobileSearchBtn = $("#mobileSearchBtn");
  if (openSearchBtn) openSearchBtn.addEventListener("click", openSearch);
  if (mobileSearchBtn) mobileSearchBtn.addEventListener("click", openSearch);
  if (searchModal) searchModal.addEventListener("click", (e) => { if (e.target === searchModal) closeModals(); });
  if (searchInput) searchInput.addEventListener("input", () => renderSearch(searchInput.value));

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openSearch();
    } else if (e.key === "Escape") {
      closeModals();
      setDrawerOpen(false);
    }
  });

  // Active Nav Section Observer (clears active state when scrolled to top hero)
  const navLinks = $$(".desktop-nav .nav-link");
  const sections = navLinks.map((l) => $(l.getAttribute("href"))).filter(Boolean);
  const clearNavAboveHero = () => {
    if (window.scrollY < 420) {
      navLinks.forEach((l) => l.classList.remove("active"));
    }
  };
  window.addEventListener("scroll", clearNavAboveHero, { passive: true });
  if ("IntersectionObserver" in window && sections.length) {
    const obs = new IntersectionObserver((entries) => {
      if (window.scrollY < 420) {
        navLinks.forEach((l) => l.classList.remove("active"));
        return;
      }
      entries.forEach((en) => {
        if (en.isIntersecting) {
          const id = "#" + en.target.id;
          navLinks.forEach((l) => l.classList.toggle("active", l.getAttribute("href") === id));
        }
      });
    }, { rootMargin: "-30% 0px -55% 0px" });
    sections.forEach((sec) => obs.observe(sec));
  }
  clearNavAboveHero();
})();
