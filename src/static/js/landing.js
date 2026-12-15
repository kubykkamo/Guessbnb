// The landing screen's script, loaded by index.html. It still sends nothing: both play buttons hand off
// by URL, because a socket opened here to create_room and hung up would seat a ghost that holds its
// seat and the room's grace window (F4). The socket that does the work belongs to room.js.

import { clearAccount, forgetYou, globalLeaderboard, readAccount, saveAccount, signIn } from "./ws.js";
// `$` comes from ui.js rather than being re-declared here — it was, and the two copies drifted in name
// only (`show` here, `banner` in ui.js) while doing the same two lines to a different element id.
// ui.js touches no DOM at import time, so pulling it into the landing page costs nothing.
import { $, BOARD_EMPTY, boardUnavailable } from "./ui.js";

const show = (message) => { $("error").textContent = message; $("error").hidden = !message; };

// The notice ships VISIBLE in the markup and this line is the only thing that hides it, which is the
// inversion that keeps the page truthful: if this ran, the script was served. See index.html's header.
$("offline").hidden = true;

// --- the six code boxes ----------------------------------------------------------------
const boxes = [...$("codeBoxes").querySelectorAll("input")];      // ROOM_CODE_LENGTH, in the markup
const codeValue = () => boxes.map((box) => box.value).join("");

boxes.forEach((box, index) => {
  box.addEventListener("input", () => {
    box.value = box.value.replace(/[^A-Za-z0-9]/g, "").slice(-1).toUpperCase();
    if (box.value) boxes[index + 1]?.focus();
  });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Backspace" && !box.value) boxes[index - 1]?.focus();
    if (event.key === "ArrowLeft") boxes[index - 1]?.focus();
    if (event.key === "ArrowRight") boxes[index + 1]?.focus();
    if (event.key === "Enter") $("join").click();
  });
  // A pasted code should fill the six boxes, not the one under the cursor.
  box.addEventListener("paste", (event) => {
    const text = (event.clipboardData.getData("text") || "").replace(/[^A-Za-z0-9]/g, "").toUpperCase();
    if (!text) return;
    event.preventDefault();
    boxes.forEach((target, at) => { target.value = (text[at] ?? "").slice(0, 1); });
    boxes[Math.min(text.length, boxes.length - 1)].focus();
  });
});

// --- going to a room --------------------------------------------------------------------
const displayName = () => {
  const name = $("name").value.trim();
  if (!name) { show("Pick a name first — the server requires one."); $("name").focus(); return null; }
  if (name.length > 24) { show("24 characters at most."); return null; }
  show("");
  return name;
};

// A deliberate visit CLEARS the stored seat: sessionStorage outlives the game, and `new=1` carries no
// code for room.js to compare, so without this the Create-room button would resume the OLD room.
const go = (query) => { forgetYou(); location.href = `/room.html?${query}`; };

$("create").onclick = () => { const name = displayName(); if (name) go(`new=1&name=${encodeURIComponent(name)}`); };
$("solo").onclick   = () => { const name = displayName(); if (name) go(`new=1&solo=1&name=${encodeURIComponent(name)}`); };

$("join").onclick = () => {
  const name = displayName();
  const code = codeValue();
  if (!name) return;
  // The boxes pin the SHAPE; the server still decides existence (`NO_ROOM`, both with the socket open).
  if (!/^[A-Z0-9]{6}$/.test(code)) { show("A room code is 6 letters or digits — fill all six boxes."); return; }
  go(`code=${code}&name=${encodeURIComponent(name)}`);
};

// --- the global leaderboard --------------------------------------------------------------
let limit = 10;          // what the last fetch asked for; Load more grows it, the endpoint caps at 50

function paintBoard(rows, requested) {
  const body = $("leaderboardRows");
  if (!rows.length) {                                      // an empty board is said, not filled in
    body.replaceChildren(rowOf(BOARD_EMPTY));
    $("more").disabled = true;
    return;
  }
  body.replaceChildren(...rows.map((row, index) => {
    const tr = document.createElement("tr");
    const rank = document.createElement("td");
    rank.className = "rank";
    rank.textContent = `${index + 1}.`;                    // the ordering IS the ranking (#L297)
    const name = document.createElement("td");
    name.textContent = row.username;
    const points = document.createElement("td");
    points.className = "tabular";
    points.textContent = `${row.global_score} pts`;
    tr.append(rank, name, points);
    return tr;
  }));
  // Fewer than asked for is the server saying there is nobody else; 50 is its own cap.
  $("more").disabled = rows.length < requested || requested >= 50;
}

async function loadBoard(next) {
  try {
    const rows = await globalLeaderboard(next);
    limit = next;
    paintBoard(rows, next);
  } catch (error) {
    $("leaderboardRows").replaceChildren(rowOf(boardUnavailable(error.message)));
    $("more").disabled = true;
  }
}

function rowOf(text) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = 3;
  td.className = "muted";
  td.textContent = text;
  tr.append(td);
  return tr;
}

$("more").onclick = () => loadBoard(Math.min(limit + 10, 50));
loadBoard(limit);

// --- back from a room that was not there -------------------------------------------------
// The refusal is discovered by room.js, which is the page that holds the socket; it sends the player
// home with the code they typed. Nothing here can check a code first: the only way to ask is to join,
// and a join that SUCCEEDS seats this browser and leaves a ghost through the grace window.
const params = new URLSearchParams(location.search);
const missing = params.get("missing");

if (missing) {
  const code = missing.toUpperCase().slice(0, boxes.length);
  boxes.forEach((box, at) => { box.value = (code[at] ?? "").slice(0, 1); });
  $("name").value = params.get("name") ?? "";
  show(`No room called ${code}. Check the code, or create a room of your own.`);
  history.replaceState(null, "", location.pathname);    // a reload is a fresh page, not this message again
}

// --- F6's own accounts -------------------------------------------------------------------
function paintIn(username) {
  $("signedOut").hidden = true;
  $("signedIn").hidden = false;
  $("accountState").textContent = `signed in as ${username}`;
  $("whoami").textContent = `Signed in as ${username} — finished games are saved to the leaderboard.`;
  $("name").value ||= username;                            // the seat name unless typed over
}

function paintOut() {
  $("signedIn").hidden = true;
  $("signedOut").hidden = false;
  $("accountState").textContent = "not signed in";
}

async function authenticate(path, button) {
  const username = $("username").value.trim();
  const password = $("password").value;
  if (!username || !password) { show("Both a username and a password, please."); return; }

  button.disabled = true;
  try {
    const session = await signIn(path, { username, password });
    saveAccount(session);
    paintIn(session.username);
    show("");
    loadBoard(limit);                                       // a new account is a row on the board
  } catch (error) {
    // Every sentence here is written for the player, by `signIn`/`authProblem`: the endpoint's own words
    // when it has them ("Wrong username or password.", "That username is taken."), the reported length
    // limit when a field broke a rule, "can't reach the server" when nothing is listening. Never a
    // status code — that belongs in an event log, and there is one on the room page.
    show(error.message);
  } finally {
    button.disabled = false;
  }
}

$("login").onclick = (event) => authenticate("/api/login", event.currentTarget);
$("register").onclick = (event) => authenticate("/api/register", event.currentTarget);
$("logout").onclick = () => { clearAccount(); paintOut(); show(""); };
$("password").addEventListener("keydown", (event) => { if (event.key === "Enter") $("login").click(); });

const stored = readAccount();
if (stored) paintIn(stored.username); else paintOut();

if (missing) boxes[Math.min(missing.length, boxes.length - 1)].focus();
else boxes[0]?.focus();
