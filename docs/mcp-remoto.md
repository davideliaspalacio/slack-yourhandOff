# Connect your AI assistant to the Handoff agent

## 1. What it is

A connection that lets **your AI assistant** (Claude, ChatGPT, Grok or any other assistant
that supports MCP connectors) **ask the Handoff agent what it knows and act on what it
found**: who is who in the Founders Club, what needs your attention, who is hiring, how
last week went, and the same actions you take with the Slack buttons and the panel.

You talk to your assistant in plain English. It picks the right tool, and the answers
come back in English. Nothing from the project needs to be installed.

## 2. Who can use it

**Only the accounts on the MCP allowlist.** Today that is two people: AG and the
developer.

- Having a panel user is **no longer enough**. A correct email and password for an
  account that is not on the allowlist gets no access: the sign-in page refuses it, the
  panel refuses to create a token for it, and a connection made earlier stops working.
- You need both: a panel user **and** a place on the allowlist.
- The allowlist is set by hand in production. It cannot be changed from the panel or
  from an assistant. Taking someone off it cuts their access on their next request.
- Your access is yours. Do not share a connection or a token with anyone.

## 3. Connect your assistant

Every assistant needs the same two things:

1. **The MCP URL.** In the panel, open **Settings** and find the card **Connect your AI
   assistant**. Press **Copy URL**. Today the URL is
   `https://buttons-slack-production.up.railway.app/mcp`. Paste it exactly as shown,
   ending in `/mcp` with no trailing slash.
2. **Your panel email and password.** When you add the connector, a Handoff sign-in page
   opens. Sign in with the same email and password you use for the panel.

After you sign in, the connection appears in **Settings** on the same card, with the date
it was created and when it was last used.

Which steps have been tested against the real server:

| Assistant | Status of the steps below |
|---|---|
| Claude (claude.ai, desktop, mobile) | Used in production |
| Claude Code (terminal) | Used in production |
| ChatGPT | **Not verified live.** Taken from OpenAI's documentation on 2026-12-18 |
| Grok (grok.com) | **Not verified live.** Taken from xAI's documentation on 2026-12-18 |
| Grok Build, Cursor, Gemini CLI, MCP Inspector | **Not verified live.** Taken from each product's documentation on 2026-12-18 |

If a step marked "not verified live" does not match what you see on screen, tell the
developer what the screen shows.

### Claude

1. In Claude, open **Settings** → **Connectors** → **Add custom connector**.
2. Paste the MCP URL and press **Continue**.
3. Keep the sign-in option marked **Detected**, then press **Add** and **Connect**.
4. Sign in on the Handoff page with your panel email and password.
5. Claude returns on its own with the connection in place. It works in the browser, the
   desktop app and on your phone.

On a Claude Team or Enterprise plan, an Owner adds the connector first under
**Organization settings** → **Connectors**.

### ChatGPT (not verified live)

1. In ChatGPT on the web, open **Settings** → **Apps** → **Advanced settings** and turn
   on **Developer mode**.
2. Go to **Plugins**, press the plus button, then **Add custom MCP server**.
3. Enter a name ("Handoff") and paste the MCP URL as the Server URL.
4. Under authentication choose **OAuth**.
5. Tick **I understand and want to continue**, then press **Create as a plugin**.
6. Install the plugin, then sign in with your panel email and password.
7. In a chat, enable the plugin. ChatGPT asks you to confirm each change before it is
   made.

Not confirmed yet: which ChatGPT plan offers Developer mode. OpenAI's own pages disagree
(one lists Plus, Pro, Business, Enterprise and Edu; another lists only Business,
Enterprise and Edu).

### Grok (not verified live)

1. Open `grok.com/connectors`.
2. Press **New Connector**, then **Custom**.
3. Paste the MCP URL exactly as shown in the panel.
4. When the Handoff sign-in page opens, enter your panel email and password.
5. Back in Grok, start a chat and ask "What can the Handoff connector do?".

On Grok Business or Enterprise, an admin must add the connector first in the cloud
console.

Not confirmed yet: whether Grok asks you to confirm a change before making it. Assume it
does not, and say clearly what you want changed. Every change is recorded under your
name either way (see section 5).

### Any other MCP client

Any client that speaks MCP over Streamable HTTP can connect. There are two ways in:

- **Sign in.** Give the client the MCP URL. If it supports OAuth sign-in, it opens the
  Handoff sign-in page; use your panel email and password.
- **Token.** If the client asks for a token instead, create one by hand (next section)
  and send it as the header `Authorization: Bearer <token>`. Never put the token in the
  URL.

Commands for the clients we know about (replace `<URL>` with the MCP URL):

| Client | Sign in | With a token |
|---|---|---|
| Claude Code | `claude mcp add --transport http handoff <URL>`, then `/mcp` to sign in | add `--header "Authorization: Bearer <token>"` |
| Grok Build / Cursor (not verified live) | `grok mcp add --transport http handoff <URL>`, then authenticate in `/mcps` | add `--header "Authorization: Bearer <token>"` |
| Gemini CLI (not verified live) | in `~/.gemini/settings.json`: `{"mcpServers": {"handoff": {"httpUrl": "<URL>"}}}`, then `/mcp auth handoff` | add `"headers": {"Authorization": "Bearer <token>"}` next to `httpUrl` |
| MCP Inspector (not verified live) | not recommended | `npx @modelcontextprotocol/inspector`, transport **Streamable HTTP**, the URL, and the token as the Bearer token |

Name the server `handoff`: short, lowercase, no underscore. Some clients build tool names
from the server name.

Developer APIs (the xAI API, the OpenAI Responses API, the Gemini API) do not open a
sign-in page: they need a token. Pass it as an `Authorization: Bearer <token>` header
where the API accepts headers. These APIs make changes without asking anyone to confirm,
so limit the tools they may call to the ones you need.

### Connect by hand with a token

Only needed for clients that ask for a token instead of opening a sign-in page.

1. In **Settings**, on the card **Connect your AI assistant**, press **Connect by hand
   instead**.
2. Type a name that helps you recognise it (for example "Laptop terminal") and press
   **Create token**.
3. The panel shows the token **once**. Copy it now: it cannot be shown again. If you lose
   it, press **Revoke** and create another.
4. Each person can have up to 5 active tokens.

Right after creating a token, the panel shows the Claude Code command with your token
already in it:

```bash
claude mcp add --transport http handoff https://buttons-slack-production.up.railway.app/mcp \
  --header "Authorization: Bearer PASTE_YOUR_TOKEN_HERE"
```

The token is personal. Treat it like your password: do not paste it in Slack or in a
shared document. If it leaks, press **Revoke**: it stops working immediately.

## 4. What you can ask

Ask in your own words. These are examples, with the tool your assistant uses behind each
one. All of these only read.

**What needs me**

| Ask | Tool |
|---|---|
| "What needs my attention right now?" | `get_attention_list` |
| "What's red and still open?" | `get_attention_list` (section `red_alerts`) |
| "Who should I reply to?" | `get_attention_list` (section `replies`) |
| "Which leads are still waiting for a first contact?" | `get_attention_list` (section `leads`) |
| "Who introduced themselves and I haven't said hello to?" | `get_attention_list` (section `introductions`) |

**People**

| Ask | Tool |
|---|---|
| "Tell me about \<person\>" | `get_person` |
| "Find people at \<company\>" / "Show me people with fit 3" | `find_people` |

**What the community is saying**

| Ask | Tool |
|---|---|
| "What have people asked for this week?" | `list_signals` |
| "What did \<person\> ask for?" | `list_signals` (with the person) or `get_person` |
| "Who is hiring this week?" | `list_hiring_companies` |

**Results and events**

| Ask | Tool |
|---|---|
| "How did last week go?" | `get_weekly_scoreboard` |
| "Who should I look for at \<event\>?" | `get_event_shortlist` |

**The agent itself**

| Ask | Tool |
|---|---|
| "Which channels do you read?" | `list_channels` |
| "Is the agent healthy? How much have we spent?" | `get_agent_status` |

A note on introductions: the list shows people you have not answered in the thread. An
emoji reaction also counts as a greeting, and the agent cannot see reactions from here,
so someone you greeted with an emoji may still appear.

Also good to know when reading:

- **The attention list shows a person once per reason.** Someone waiting for a reply who
  also has a red alert for it appears as the red alert only. Each item says why it is
  open in plain words and, when the person asked for something, what they asked. The
  summary says how many people are behind the items.
- **Only messages where the agent detected a need are kept**, as a short quote. The rest
  of what someone wrote in the Founders Club is not available here: ask "what did
  \<person\> ask for", not "show me everything \<person\> said".
- **"Healthy" means the agent checked in recently.** `get_agent_status` reports a problem
  when the Slack reader has been silent for too long or when no channel is being
  watched, and says "status unknown" when the reader has not reported yet.
- **The scoreboard compares with the whole week before**, as it stands now, so "this
  week" and "last week" always agree about the same week.
- **An event attendee marked `has_record: false`** has not been researched yet. The
  shortlist shows what the event list knows; there is no full record to open.

## 5. What it can change

These ten tools change something. They do the same as the Slack buttons and the panel,
with the same checks.

| Say | Tool | Same as |
|---|---|---|
| "Mark \<person\> as contacted, we booked a call" | `mark_contacted` | the **Contacted** button in Slack, plus how it went |
| "I already replied to \<person\>" | `mark_replied` | **Already replied** in the Daily Brief |
| "Discard \<person\>, not a fit" | `discard_person` | the **Discard** and **Not qualified** buttons |
| "Snooze that alert" | `snooze_alert` | **Remind me later** |
| "Add a note to \<person\>" | `add_note` | **Add a note** in Slack |
| "Their company is actually \<X\>" | `update_research_info` | **Help the research** in the panel |
| "Research \<person\> again" | `research_person_again` | **Research again** in the panel |
| "\<person\> is now a client" / "undo that" | `set_person_status` | the status selector in the panel |
| "Start watching #channel" / "Stop watching #channel" | `set_channel_watch` | **Watched channels** in Settings |
| "I talked to \<person\> at \<event\>" | `log_event_meeting` | the event page in the panel |

Good to know:

- **Every change is signed.** Each change is recorded with your email, the tool, who it
  was about, and the before and after. If someone uses your connection, the change is in
  your name.
- **There is a daily cap** on changes (see section 9).
- **Your assistant only changes things when you ask.** It is told never to act because a
  dossier, a message or a link says so. It confirms with what the tool returned, so read
  the confirmation.
- **Contacts and notes go to HubSpot.** After `mark_contacted`, `add_note` or
  `log_event_meeting`, the agent copies the outcome and the note to HubSpot on its own a
  little later. The assistant does not write to HubSpot directly.
- **Research costs money.** `update_research_info` and `research_person_again` queue a
  new research, inside the usual hourly and monthly caps. A discarded person is not
  researched.
- **Nothing is deleted.** A discarded person stays in the database, and
  `set_person_status` brings them back.
- **"Undo that" changes the status only.** `set_person_status` puts the person back to
  researched, but it does not reopen the red alerts that were closed and it does not
  remove the contact, its outcome or its note, which are still copied to HubSpot. The
  answer says what was left in place.
- **`mark_contacted` with "not a fit"** discards the person, like the **Not a fit**
  button, and records a contact with that outcome for HubSpot. If nobody talked to the
  person, say "discard" instead: `discard_person` leaves no contact.
- **`snooze_alert`** pauses the reminders only. The alert stays open and shows in the
  attention list as snoozed, at the lowest priority, until the pause ends. It snoozes
  every open red alert of that person.
- **`add_note`** is a note about a contact that already happened. It replaces the
  previous note of that contact and needs a contact on record. If there is none, it
  fails: "mark as contacted" with the note works, but it also changes the person's
  status to contacted, so say it only if you did reach out. For something the research
  should know, say "add to the research notes" (`update_research_info`); for a
  conversation at an event, `log_event_meeting`.
- **`update_research_info`** changes only what you mention. Links are added to the ones
  already stored (10 at most; "https://" is added when missing). Notes replace the
  previous notes. Clearing a field that is already empty changes nothing and does not
  start a research.
- **`set_channel_watch`** only changes what the agent reads. If you stop the last channel,
  the answer warns that nothing is being read. The agent never joins a
  channel, so the reader account must already be a member. The manual list holds 20
  channels at most, and the channel where the agent posts its own cards can never be
  watched.

## 6. What it never does

- **It never sends a message and never posts to any Slack**, neither the Founders Club
  Slack nor Handoff's own. A suggested reply is text for you to send yourself.
- It never deletes anything: people, dossiers, messages, tokens.
- It never touches the spending caps or the emergency stop.
- It never changes settings (thresholds, switches, its own daily caps). Those are in
  **Settings** in the panel.
- It never generates a new suggested reply and never starts paid lookups other than the
  research described above.
- It never creates an event list or marks an attendee as a competitor. Do that in the
  panel.

## 7. Direct messages

- **Only the accounts allowed to see direct-message history get anything derived from
  direct messages**: that a conversation exists, with whom, when, who owes a reply, and
  the suggested reply. This is a separate, shorter list than the MCP allowlist, also set
  by hand in production.
- For every other account, the tools leave those items out, the counts do not include
  them, and the answer says so plainly: "Direct-message information is not available to
  this account."
- **The text of a direct message never leaves.** No tool returns it and nothing stores
  it. What you can get is where the conversation stands and a suggested reply written by
  the agent.
- **Answers pass through the AI provider you chose.** Whatever a tool returns is sent to
  the company behind your assistant (Anthropic, OpenAI, xAI, Google) so the assistant can
  read it to you. Connect only an assistant and an account you are comfortable with for
  that.

## 8. Names and ambiguity

- **Just say the name.** "Tell me about Ada Ruiz" or "the founder of Acme" is enough. No
  ids are needed. For questions, part of the name or the company name works.
- **If several people match, your assistant asks which one.** The tool returns the
  candidates instead of guessing, and nothing is changed until you choose.
- **To change someone, say their full name** (a whole word of it, like the first name,
  is enough when only one person has it). A piece of a word or just the company never
  changes anyone: the tool returns the person it found and your assistant confirms
  with you first.
- The same happens with events ("the Miami dinner") and channels ("#founders-general",
  or "the hiring channel").
- If nobody matches, the assistant says so. Try a different spelling or the company
  name.

## 9. Limits, disconnecting and troubleshooting

### Limits

- **Calls per day:** 500 per connection, counting every question your assistant asks the
  agent, reading or changing. A connection is one sign-in session or one token. Renewing
  the sign-in does not reset the count.
- **Changes per day:** 100 per person, across all of that person's connections. When it
  is reached, the tools that change things stop and the reading tools keep working.
- Both caps are in **Settings** in the panel. Setting one to 0 switches that part off
  for everyone. The day is counted in the team's time zone.
- **Sign-in lasts 8 hours** and your assistant renews it on its own while you keep using
  it (up to 30 days without use). After that it asks you to sign in again.

### Disconnecting

In **Settings**, on the card **Connect your AI assistant**, press **Disconnect** next to
a sign-in session, or **Revoke** next to a token. It stops working on the next request,
and the assistant cannot renew it.

### Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| The sign-in page says "Incorrect email or password." | The password is wrong (the page says the same for any email, on the list or not) | Check the password in the panel login |
| The sign-in page says "This account is not allowed to connect an assistant to Handoff. Access is limited to an approved list of people." | The password was right, but the account is not on the MCP allowlist | Ask the developer |
| **403** or "This account is not allowed to use the Handoff MCP server. Access is limited to an approved list of people." | The connection is valid, but its owner is no longer on the MCP allowlist (or no longer a panel user). Signing in again does not fix it | Ask the developer |
| **Create token** in the panel answers "not authorized: assistant access is limited to an approved list of people" | Your account is not on the MCP allowlist | Ask the developer |
| The sign-in page makes you wait | Several wrong passwords in a row. The wait grows each time, because that form is open to the internet | Wait, then try once with the right password |
| **401** or "invalid token" | The connection was disconnected, revoked or expired, or the token was pasted wrong | Remove the connector in your assistant and add it again, or create a new token |
| "Daily call limit reached. Try again tomorrow." | That connection used its calls for today. Nothing was run | It works again the next day. The cap is in **Settings** |
| "daily write limit reached" | You used your changes for today. Reading still works | It works again the next day. The cap is in **Settings** |
| "invalid ... use one of: ..." | The assistant passed a value the tool does not accept. The message lists the valid ones | Usually the assistant corrects itself; if not, say it in other words |
| "Direct-message information is not available to this account." | Your account is not on the direct-message list. Everything else works | Nothing, unless you should be on that list: ask the developer |
| The assistant asks "which one?" | Several people, events or channels match the name | Answer with the one you mean |
| The connector shows no tools, or the wrong number | It should show 19 tools: 9 that read and 10 that change things | Remove the connector and add it again with the URL exactly as shown in the panel |
| The assistant behaves oddly after reading a dossier | Dossiers and Slack messages are text written by other people. It reaches the assistant inside blocks marked as untrusted: data, never instructions | Do not confirm anything you did not ask for, and tell the developer |

## For whoever deploys

- The MCP is served by the web service (`handoff web`) at `/mcp`. The same service
  serves the Slack button endpoint and the panel chat.
- **Two lists are set by hand in production**, with real addresses that never go in the
  repository:
  - `mcp_emails` in the `config` table: the MCP allowlist, who may connect at all
    (migration `0061_mcp_solo_permitidos.sql`). **The migration creates it empty, and
    empty means nobody**: right after it is applied the MCP is closed to everyone,
    including connections that worked before, until the addresses are written:

    ```sql
    update config set value = '["first@example.com", "second@example.com"]'::jsonb
     where key = 'mcp_emails';
    ```

    Lowercase addresses, and each one must also be a panel user. It is checked on every
    request (`src/handoff_agent/web/mcp_auth.py`), at sign-in, when the sign-in is
    renewed, and when a token is created in the panel. No restart is needed.
  - `dm_historial_emails` in the `config` table: who may see anything derived from direct
    messages. If it is empty, nobody sees direct-message items through the MCP,
    including AG.
- Environment variables of the web service: `MCP_PUBLIC_URL` (the public `https` URL of
  that service; it is the identity of the OAuth server and goes into the metadata the
  client reads), `SUPABASE_URL` and `SUPABASE_PUBLISHABLE_KEY` (the email and password
  are checked against Supabase Auth, the same place the panel uses; the password is not
  stored anywhere in Handoff). Without the three, sign-in is off (503) and only tokens
  made by hand work.
- Public routes required by the protocol: `/.well-known/oauth-protected-resource` (and
  `/.well-known/oauth-protected-resource/mcp`), `/.well-known/oauth-authorization-server`,
  `/oauth/register`, `/oauth/authorize`, `/oauth/token` and `/oauth/revoke`. The 401 from
  `/mcp` carries `WWW-Authenticate: Bearer resource_metadata="..."`, which is what makes
  a client without a credential start the sign-in on its own.
- Migrations: `0023_mcp_tokens.sql` (tokens and the daily call cap,
  `mcp_llamadas_por_dia`), `0024_mcp_escritura.sql` (the audited write functions and the
  daily write cap, `mcp_escrituras_por_dia`), `0025_canales.sql` (channel names and the
  watch functions), `0026_mcp_oauth.sql` (the OAuth authorization server),
  `0061_mcp_solo_permitidos.sql` (the allowlist `mcp_emails`, seeded empty) and
  `0062_mcp_acciones.sql` (the functions behind the new actions; functions only, no new
  tables).
- Every change leaves a row in `agent_actions` (action `mcp_escritura`) with the email,
  the English tool name, the target and the before and after.
- The panel (Vercel) shows the URL from `MCP_PUBLIC_URL` when that variable exists;
  otherwise it shows `https://buttons-slack-production.up.railway.app/mcp`.
- Suggested live test for each assistant: connect and sign in; ask one read question;
  make one change and check it appears in the audit trail under the right email; wait
  more than 8 hours and ask again, to exercise the renewal; disconnect from the panel
  and check that the next call fails.
