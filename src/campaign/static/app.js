import { sheetView } from "./sheet.js";
import { campaignList, campaignView, entityView, sessionView, sourceView } from "./campaigns.js";
import { encounterView } from "./encounter.js";
import { accountView, adminView } from "./admin.js";
import { shareView, pendingShare } from "./share.js";
import { whoami, checkClaude, toast, api, currentCampaign, inCampaign } from "./util.js";

// Opening the app: the campaign you were in last, or your campaigns to pick one.
async function home() {
  const slug = currentCampaign();
  const campaigns = slug ? await api("GET", "/api/campaigns") : [];
  const c = campaigns.find((x) => x.slug === slug);
  if (c) {
    history.replaceState(null, "", `#/campaigns/${c.slug}`);  // its address, without another hashchange
    inCampaign(c);
    return campaignView(c.slug, "ask");
  }
  inCampaign(null);
  return campaignList();
}

const routes = [
  [/^#\/characters\/(\d+)$/, (m) => sheetView(m[1]), "characters"],
  [/^#\/admin$/, () => adminView(), "admin"],
  [/^#\/account$/, () => accountView(), "account"],
  [/^#\/share$/, () => shareView(), "campaigns"],
  [/^#\/campaigns\/([^/]+)\/source\/(\d+)$/, (m) => sourceView(m[1], m[2]), "campaigns"],
  [/^#\/campaigns\/([^/]+)\/entity\/(\d+)$/, (m) => entityView(m[1], m[2]), "campaigns"],
  [/^#\/campaigns\/([^/]+)\/session\/(\d+)$/, (m) => sessionView(m[1], m[2]), "campaigns"],
  [/^#\/campaigns\/([^/]+)\/encounters\/(\d+)$/, (m) => encounterView(m[1], m[2]), "campaigns"],
  [/^#\/campaigns\/([^/]+)\/ask\/(\d+)$/, (m) => campaignView(m[1], "ask", m[2]), "campaigns"],
  [/^#\/campaigns\/([^/]+)(?:\/(\w+))?$/, (m) => campaignView(m[1], m[2] || "ask"), "campaigns"],
  [/^#\/campaigns\/?$/, () => campaignList(), "campaigns"],
  [/^.*$/, () => home(), "campaigns"],
];

let current = 0;

// A page in a campaign makes it the one you're in (a character's sheet does too, in sheet.js).
async function remember(slug) {
  const c = (await api("GET", "/api/campaigns").catch(() => [])).find((x) => x.slug === slug);
  if (c) inCampaign(c);
}

async function route() {
  const hash = location.hash;
  const view = document.getElementById("view");
  const token = ++current;
  for (const [re, render, nav] of routes) {
    const m = hash.match(re);
    if (!m) continue;
    document.querySelectorAll("[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === nav));
    document.getElementById("switch").classList.toggle("active", /^#\/campaigns\/?$/.test(hash));
    try {
      const el = await render(m);
      if (token === current) view.replaceChildren(el);
      const slug = hash.match(/^#\/campaigns\/([^/]+)\//)?.[1] || hash.match(/^#\/campaigns\/([^/]+)$/)?.[1];
      if (slug && token === current) remember(slug);
    } catch (err) {
      if (token === current) view.replaceChildren(Object.assign(document.createElement("p"), { className: "empty", textContent: err.message }));
    }
    return;
  }
}

window.addEventListener("hashchange", route);
route();

// The service worker receives what other apps share to Campaign (share.js).
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

// A transcript shared before a sign-in got in the way is still waiting: offer it.
if (location.hash !== "#/share") {
  pendingShare().then((shared) => shared && toast("A shared transcript is waiting", false,
    { label: "Open", run: () => { location.hash = "#/share"; } }));
}

// With sign-in on, show who's signed in, and the admin page to admins.
whoami().then((me) => {
  if (me.local) return;
  document.getElementById("account-email").textContent = me.email;
  document.getElementById("account").hidden = false;
  document.getElementById("admin-link").hidden = !me.is_admin;
}).catch(() => {});

// Out of API budget? Say so on every page, and notice when it's back.
checkClaude();
setInterval(checkClaude, 5 * 60 * 1000);
