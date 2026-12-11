# Cloudflare cheat sheet: status pages (and LobbyPi) from anywhere

Goal for today: `https://status.<your-domain>` shows Device Inventory's status pages to anyone with a link,
and `https://lobby.<your-domain>` reaches LobbyPi behind a sign-in for IT. No ports are opened on the
firewall: a small program inside the network (`cloudflared`) connects out to Cloudflare.

Examples below use `hudsonit.org`. Replace it with the domain you buy, and the IP addresses with yours.

> **Don't publish the full help desk (the IT side, port 5000) yet.** Requests arriving through the tunnel
> look to Device Inventory as if they came from its own computer, so they would get in everywhere, Settings
> included. Device Inventory needs a small update to recognize Cloudflare visitors first. The status pages
> are safe: that address serves nothing else.

---

## 1. Account and domain (10 minutes)

1. Sign up at **dash.cloudflare.com** with an IT address (for example a shared IT account, not a personal one).
2. **Domain Registration → Register Domains**, search for the name (e.g. `hudsonit.org`), buy it (about $10/year,
   sold at cost). It's added to the account and its DNS is managed by Cloudflare automatically.
3. Optional but recommended: **Manage Account → Members**, add a second IT person as Administrator.

## 2. Zero Trust (5 minutes)

1. In the dashboard, open **Zero Trust**.
2. Choose a **team name** (e.g. `hudson-it`). Sign-in pages will be at `hudson-it.cloudflareaccess.com`.
3. Choose the **Free** plan (up to 50 users). It may ask for a payment method even for the free plan.

## 3. The tunnel (10 minutes)

1. **Zero Trust → Networks → Tunnels → Create a tunnel → Cloudflared**. Name it e.g. `hudson-campus`.
2. Pick the operating system of the computer that will run it: **the computer running Device Inventory**
   (it must be on, and able to reach everything you publish).
3. Copy the install command shown (it contains the tunnel's token) and run it on that computer:
   - **Windows:** an *administrator* Command Prompt, paste the command. It installs `cloudflared` as a service
     that starts with Windows.
   - **Mac:** Terminal, paste the commands (install with Homebrew, then `sudo cloudflared service install <token>`).
   - **Linux / Raspberry Pi:** paste the commands shown for Debian.
4. Back on the page, wait for **Connectors: Healthy / Connected**, then **Next**.

## 4. Publish the status pages (5 minutes)

On the tunnel's **Public hostnames** (newer dashboards call them **Published application routes**) → **Add**:

| Field | Value |
|---|---|
| Subdomain | `status` |
| Domain | `hudsonit.org` |
| Path | *(leave empty)* |
| Service type | `HTTP` |
| URL | the **Wi-Fi address and status port** from Help Desk → Status pages, e.g. `10.0.9.40:8080` |

Save. Cloudflare creates the DNS record and the https certificate by itself.

**Test:** on your phone *with Wi-Fi off*, open `https://status.hudsonit.org/` . You should see "This address only
shows help desk request status pages" (that's correct: the address answers nothing but status links).

## 5. Point Device Inventory's links at it (2 minutes)

1. Device Inventory → **Help Desk → Status pages → Address for status links**: `https://status.hudsonit.org` → Save.
2. Send the help desk mailbox a test email. The "see where it stands" link in the reply should start with
   `https://status.hudsonit.org/status/` and open from your phone off Wi-Fi.

(Links in emails sent before this keep the old campus address.)

## 6. LobbyPi, behind a sign-in (10 minutes)

**First the sign-in rule (Access application):**

1. **Zero Trust → Access → Applications → Add an application → Self-hosted**.
2. Name `LobbyPi`, session duration e.g. 24 hours. **Add public hostname**: subdomain `lobby`, domain `hudsonit.org`.
3. Policy: name `IT team`, Action **Allow**, Include → **Emails** → your IT addresses
   (e.g. `you@thehudsonschool.org`, `colleague@thehudsonschool.org`).
4. Login method: leave **One-time PIN** on for today (Cloudflare emails a code to those addresses). Save.

**Then the route** (on the tunnel, as in step 4): subdomain `lobby`, service `HTTP`, URL = LobbyPi's address and
port, e.g. `10.0.3.15:80`.

**Test:** `https://lobby.hudsonit.org` asks for your email, sends a code, then shows LobbyPi. An address not on
the list never gets a code.

> Create the Access application **before** (or together with) the route, so there's never a moment the page is
> public. Do the same for anything else with an admin page.

## 7. Later (not needed today)

- **Sign in with Google instead of emailed codes:** Zero Trust → Settings → Authentication → Login methods →
  Add → Google. It asks for a Google Cloud OAuth client (Web application) with
  - Authorized JavaScript origin: `https://hudson-it.cloudflareaccess.com`
  - Authorized redirect URI: `https://hudson-it.cloudflareaccess.com/cdn-cgi/access/callback`
  
  (Create it in the same Google Cloud project as the help desk mailbox.) Then pick Google in each application.
- **Status pages for staff only:** add an Access application for `status.hudsonit.org` with Include → **Emails
  ending in** `@thehudsonschool.org`. Staff then sign in once before seeing a status page.
- **The full help desk from anywhere:** after Device Inventory's Cloudflare update, publish
  `helpdesk.hudsonit.org` → the Ethernet address and port 5000, **always behind an Access application for IT**.

## If something doesn't work

| Symptom | Likely cause |
|---|---|
| Tunnel shows *Down* | The computer is off or asleep, or `cloudflared` isn't running (Windows: Services → Cloudflared). |
| `status.…` shows *Bad gateway (502)* | Device Inventory isn't running, or the URL in the route doesn't match the Wi-Fi address and port shown in its window. |
| Status link says *Not found* | The ticket was created before step 5, or status pages are turned off. |
| Works on campus but not off it | The email still has the campus address (step 5), or the phone is still on school Wi-Fi. |
| No PIN email arrives | The address isn't in the Access policy exactly as typed, or it's in spam. |

Keep the computer running Device Inventory from sleeping, and give it fixed addresses (DHCP reservations):
the tunnel's routes point to them.
