// The lobby: the one section that is fully wired. Everything on it is a command the server answers
// today — set_settings, start_game — and everything it shows came from a frame, not from a guess.

import { $, banner } from "./ui.js";
import { knownCities } from "./ws.js";

export function initLobby(socket) {
  const seats = new Map();          // player_id -> {display_name, is_host, connected, score}
  let meId = null;
  let started = false;
  let savedCity = null;              // the city the SERVER says this room has, not what the select shows

  $("copyCode").onclick = async () => {
    try {
      await navigator.clipboard.writeText($("lobbyCode").textContent);
      $("copyCode").textContent = "Copied";
      setTimeout(() => { $("copyCode").textContent = "Copy"; }, 1200);
    } catch {
      banner("Your browser would not let the page copy — the code is " + $("lobbyCode").textContent);
    }
  };

  $("save").onclick = () => {
    // No client-side range check that matters: rounds is `ge=3, le=10` in protocol.py and a value
    // outside it comes back as an error frame with the socket alive. The input's min/max is a
    // keyboard hint, not the wall.
    command("set_settings", { city: $("city").value, rounds: Number($("rounds").value) });
  };

  $("start").onclick = () => {
    // A room has no city until someone presses Save, and the dropdown hides that: its first option is a
    // fallback kept so the lobby is never blank. Sending start_game anyway asks the server to draw on a
    // NULL city, and it answers "Not enough listings in 'None' within (500, 20000): needed 5, got 0" —
    // true, and no help to whoever pressed the button. Guests are left alone, because the server's
    // NOT_HOST is the better sentence for them and it says nothing about a Save they cannot make.
    if (savedCity === null && seats.get(meId)?.is_host) {
      banner("Save the room settings first — pick a city and press Save.");
      return;
    }
    started = true;                    // optimistic only: the server decides, and a refusal puts the
    $("start").disabled = true;         // button back through the error handler in room.js
    command("start_game", {});
  };

  function command(t, data) {
    try {
      socket.send(t, data);
      banner("");
    } catch (error) {
      banner(error.message);           // e.g. "cannot send set_settings: socket is absent"
    }
  }

  // Cities come from the server. If /api/cities is unreachable the single seeded option stays, so
  // the lobby is still usable rather than blank.
  knownCities().then((cities) => {
    if (!cities.length) return;
    const current = $("city").value || "Prague";
    $("city").replaceChildren(...cities.map((city) => {
      const option = document.createElement("option");
      option.value = option.textContent = city;
      return option;
    }));
    if (cities.includes(current)) $("city").value = current;
  }).catch((error) => banner(`${error.message} — the city list could not be loaded`));

  function renderSeats() {
    $("seats").replaceChildren(...[...seats.entries()].map(([id, player]) => {
      const row = document.createElement("li");
      row.className = "seat" + (id === meId ? " me" : "");
      const name = document.createElement("strong");
      name.textContent = player.display_name;
      row.append(name);
      const tags = [];
      if (id === meId) tags.push("you");
      if (player.is_host) tags.push("host");
      if (player.connected === false) tags.push("away");
      if (player.score) tags.push(`${player.score} pts`);
      if (tags.length) row.append(...tags.map((tag) => {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = tag;
        return chip;
      }));
      return row;
    }));
    $("waiting").textContent = seats.size > 1 ? "" : "Waiting for other players…";
  }

  return {
    // Replaced wholesale rather than appended to: `lobby_updated` is the room's roster, and a client
    // that maintained its own would drift the moment a peer dropped between two frames.
    seats(players) {
      if (!players) return;
      seats.clear();
      for (const player of players) seats.set(player.player_id, player);
      renderSeats();
    },

    identity(id) { meId = id; renderSeats(); },

    player(player) { seats.set(player.player_id, { ...seats.get(player.player_id), ...player }); renderSeats(); },

    drop(playerId) { seats.delete(playerId); renderSeats(); },

    settings(settings) {
      if (!settings) return;
      savedCity = settings.city || null;      // null here is the room saying "never saved"
      if (settings.city) $("city").value = settings.city;
      if (settings.rounds) $("rounds").value = settings.rounds;
    },

    // A refused start_game leaves the room in LOBBY and the player still seated, so the button comes
    // back rather than the page pretending the game began.
    reopen() { if (started) { started = false; $("start").disabled = false; } },
  };
}
