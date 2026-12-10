# Codex Claude Relay

[English](README.md) · [简体中文](README.zh-CN.md) · Deutsch

Ich nutze dieses macOS-Plugin, um einen Snapshot eines Projekts und meine Testbelege für ein Review an Claude Code zu schicken. Das Skript gibt das Ergebnis als JSON im aufrufenden Codex-Task aus und speichert einen Markdown-Bericht. Standardmäßig bittet es außerdem Claude Desktop, die Review-Session zu öffnen.

## Offline ausprobieren

Ich führe diese Befehle im Wurzelverzeichnis eines frischen Clones aus. Die Tests nutzen die Python-Standardbibliothek und lokale Platzhalter für den Reviewer und Desktop. Sie brauchen weder ein Konto noch eine Netzwerkverbindung.

```sh
python3 -B scripts/relay.py --help
python3 -B scripts/relay.py review --help
python3 -B -m unittest discover -s tests -v
```

Ich habe dieses Release auf Apple Silicon mit macOS 26.2 und Python 3.14.6 getestet. Der Prozess-Supervisor braucht einen Python-Build, der `os.waitid` und `os.WNOWAIT` bereitstellt. Das Plugin-Manifest liegt in [.codex-plugin/plugin.json](.codex-plugin/plugin.json), und die [Skill-Anweisungen](skills/relay/SKILL.md) beschreiben, wie man es aus Codex heraus verwendet. Das Skript lässt sich auch direkt aus einem Checkout starten.

Um das zurückgegebene JSON zu sehen, verwende ich den mitgelieferten Platzhalter mit einem kleinen Projekt. Dieses Beispiel nutzt eine synthetische Task-ID, lässt seine Dateien in einem temporären Verzeichnis und gibt den Speicherort des gespeicherten Berichts aus.

```sh
(
  set -eu
  demo=$(mktemp -d)
  mkdir "$demo/project"
  printf '%s\n' 'example' > "$demo/project/sample.txt"
  printf '%s\n' 'Check that sample.txt contains example.' > "$demo/handoff.md"
  cp tests/fixtures/fake_claude.py "$demo/reviewer"
  chmod 700 "$demo/reviewer"
  task=$(python3 -B -c 'from uuid import UUID; print(UUID(int=1))')
  relay_demo() {
    env -i PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 CODEX_THREAD_ID="$task" FAKE_CLAUDE_CALLS="$demo/calls" \
      python3 -B scripts/relay.py "$@"
  }
  relay_demo review --project "$demo/project" --handoff "$demo/handoff.md" \
    --claude-bin "$demo/reviewer" --desktop off --run-dir "$demo/run" > "$demo/review.json"
  relay_demo result --run-dir "$demo/run" > "$demo/saved.json"
  cmp "$demo/review.json" "$demo/saved.json"
  cat "$demo/saved.json"
)
```

## Ein Review starten

Ich beginne in dem Codex-Task, der den Bericht erhalten soll. Für ein echtes Review brauche ich die offizielle Claude Code CLI, ein angemeldetes First-Party-Abokonto und Zugang zum Dienst. Liegt die ausführbare Datei außerhalb meines Suchpfads, gebe ich sie mit `--claude-bin` an. Das Relay prüft den Login-Status, die Version und die angebotenen Review-Optionen der CLI. Es lehnt die alternativen Authentifizierungseinstellungen ab, die im [Runner](relay/runner.py) aufgeführt sind. Ein echter Aufruf verbraucht das Kontingent des Kontos. Für eine Übergabe an den Desktop brauche ich außerdem Claude Desktop.

1. Ich lege die Dateien, die ich prüfen lassen will, in ein Projektverzeichnis. Ich schreibe eine nicht leere UTF-8-Übergabe von höchstens 128 KiB mit meinen Abnahmekriterien, Testbefehlen, Exit-Codes und der relevanten Ausgabe.
2. Ich rufe den Unterbefehl `review` des Skripts auf, mit dem Verzeichnis als `--project` und der Übergabedatei als `--handoff`. Pfade mit Leerzeichen setze ich in Anführungszeichen. Mit `--desktop off` überspringe ich die Übergabe, mit `--model` wähle ich ein Modell. Jeder Lauf hat genau eine Review-Runde.
3. Ich verwende die `CODEX_THREAD_ID` des aufrufenden Tasks. Ist sie nicht verfügbar oder fehlerhaft, übergebe ich die geprüfte ID dieses Tasks mit `--thread-id`. Sind beide gültig, müssen sie übereinstimmen.
4. Ich behalte das `run_dir`, das im JSON ausgegeben wird. Standard ist ein eindeutiges Verzeichnis unter `.relay/runs/` im Projekt. Mit `--run-dir` kann ich ein neues Verzeichnis wählen. Das Review-Timeout liegt standardmäßig bei 600 Sekunden und akzeptiert positive Werte bis 3600. Das Desktop-Timeout liegt standardmäßig bei 45 Sekunden und akzeptiert positive Werte bis 120.

Vor dem Start prüfe ich den Umfang des Projekts. Der Snapshot kann nicht getrackte Dateien enthalten. Er überspringt Symlinks, Git-Metadaten, das aktuelle Run-Verzeichnis, gängige Abhängigkeitsverzeichnisse und ausgewählte Dateinamen für Zugangsdaten. Er liest weder die Ignore-Regeln des Projekts noch durchsucht er Dateiinhalte nach Secrets. Er akzeptiert bis zu 2,000 Dateien, 2 MiB pro Datei und 20 MiB insgesamt. Die Übergabe und die erzeugten Run-Aufzeichnungen halte ich privat.

Der Review-Befehl aktiviert die Tools Read, Glob und Grep der CLI. Für Tests, die ich ausgeführt habe, liefere ich Belege. Der Reviewer erhält die Anfrage, den Snapshot zu prüfen, und kann meine Tests über diese Tools nicht erneut ausführen.

## Das Ergebnis lesen

Ich lese stdout auch dann, wenn das Skript mit einem Fehler endet. Die Exit-Codes von `review` und `result` lese ich so:

* `0` bedeutet, das Urteil ist `PASS` und die Desktop-Übergabe wurde bestätigt oder ist deaktiviert.
* `2` bedeutet, das Urteil ist `NEEDS_CHANGES` oder `INCOMPLETE` und die Übergabe wurde bestätigt oder ist deaktiviert. Ungültige Kommandozeilensyntax endet ebenfalls mit 2 und gibt die Usage auf stderr aus.
* `3` bedeutet einen Fehler bei Eingabe, Login, Ausführung, Antwort oder Speicherung. Manche Speicherfehler treten nach einem gültigen Review auf. Konnten die Dateien nicht geschrieben werden, prüfe ich `persistence_error` und behalte stdout.
* `4` bedeutet, dass ein gültiges Review vorliegt, die angeforderte Desktop-Übergabe aber nicht geklappt hat.
* `124` bedeutet, dass das Review in ein Timeout gelaufen ist. `130` bedeutet, dass es abgebrochen wurde.

Ich verwende `status`, `result`, `cancel` oder `desktop` mit dem gespeicherten `--run-dir` und der ursprünglichen Task-ID. Eine Abbruchanfrage schreibt eine Markierung für die aktive Phase. Danach prüfe ich den Status. Verschwindet ein Supervisor, kann das Review als `STALE` markiert werden oder die Übergabe Aufmerksamkeit brauchen. Das Aufräumen der Prozesse bleibt dann unbestätigt.

Das JSON liefert mir Urteil, Befunde, Prüfungen und Pfade zu den vorhandenen Belegen. Der Bericht bezieht sich auf den gespeicherten Snapshot. Ein späterer Fix braucht ein eigenes Review. Der Unterbefehl `desktop` versucht die Übergabe der gespeicherten Session erneut, ohne ein zweites Review zu starten. Die Übergabe hängt von den englischen Terminal-Meldungen der CLI ab. `REQUESTED` bedeutet, dass die CLI die Übergabe bestätigt hat und erfolgreich beendet wurde. Ob die Session sichtbar ist, prüfe ich selbst im Code-Tab.

Die Schnittstellen und früheren Implementierungen, die ich herangezogen habe, habe ich in [SOURCES.md](SOURCES.md) festgehalten.
