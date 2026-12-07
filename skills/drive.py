"""Google Drive (the work account, system/google_account.py): "find the budget sheet in my drive", "search drive for
onboarding", "what did I edit yesterday", "read the design doc" / "summarise the launch plan doc" (Google Docs,
Sheets and Slides read as text; "summarise it" and "read the rest" carry on as for any long text).

A name that isn't in Drive falls through to your own files (skills/documents.py).

"What's been shared with me" lists files people shared with you lately, "open what Rahul shared" / "open the
latest shared file" opens one, and "read" / "summarise what Priya shared" reads a shared Doc, Sheet or Slides; and by itself, every 2 minutes, a newly
shared Doc, Sheet or file is said ("Rahul shared Budget 2026, a sheet, with you") with a card to open it (settings
google share_alerts: false turns it off). Shared links pasted into Chat or mail come with those messages instead.

"Download the second one" (or "save it to my documents") off the last Drive card saves it to Downloads, a Doc, Sheet
or Slides as .docx / .xlsx / .pptx, never over a file there; then the files skill takes it as "it". "Download this" /
"download that sheet" takes the Doc, Sheet, Slides or Drive file open in Chrome first (its link, else its window
title), and "download the budget sheet from drive" finds it first. On a Drive folder, "all" (to "Which one should
I download?") or "download this folder" / "download everything" saves the whole folder, its folders kept, into
Downloads/<folder name>/ in the background."""
import os
import re
import shlex
import threading
import time

from skills.files import FRESH, remember
from skills.google_common import GoogleSkill, cell, clock, day_word, first_name, parse_time, person, rfc
from skills.helpers import HOME, NTH, ORDINALS, and_list
from system import chrome_link, desktop, fileops
from system import google_account as google

KINDS = {"document": "doc", "spreadsheet": "sheet", "presentation": "slides", "folder": "folder", "pdf": "PDF",
         "form": "form"}
EXPORT = {"application/vnd.google-apps.document": "text/plain", "application/vnd.google-apps.spreadsheet": "text/csv",
          "application/vnd.google-apps.presentation": "text/plain"}
# Google's own files download as Office files; the rest as they are.
OFFICE = {"application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml"
                                                   ".document", ".docx"),
          "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml"
                                                      ".sheet", ".xlsx"),
          "application/vnd.google-apps.presentation": ("application/vnd.openxmlformats-officedocument."
                                                       "presentationml.presentation", ".pptx"),
          "application/vnd.google-apps.drawing": ("application/pdf", ".pdf")}
FOLDER = r"(?: (?:to|into|in) (?:my |the )?(downloads|documents|desktop)(?: folder)?)?"
# a Google file's id in its link: docs.google.com/spreadsheets/d/<id>/edit, drive.google.com/file/d/<id>, ?id=<id>
FILE_LINK = re.compile(r"docs\.google\.com/(?:document|spreadsheets|presentation|drawings)/(?:u/\d+/)?d/([\w-]{20,})|"
                       r"drive\.google\.com/(?:(?:u/\d+/)?file/d/|open\?id=|uc\?(?:export=\w+&)?id=)([\w-]{20,})")
# a Drive list in the browser: My Drive, a folder, Shared with me, Recent, Starred
FOLDER_VIEW = re.compile(r"drive\.google\.com/(?:drive/(?:u/\d+/)?(?:(my-drive|home|recent|starred|shared-with-me)|"
                         r"folders/([\w-]{10,}))|(?:\?|$))")
VIEWS = {"my-drive": ("'root' in parents", "folder,name"), "my drive": ("'root' in parents", "folder,name"),
         "shared-with-me": ("sharedWithMe", "sharedWithMeTime desc"), "shared with me": ("sharedWithMe", "sharedWithMeTime desc"),
         "recent": (None, "viewedByMeTime desc"), "home": (None, "viewedByMeTime desc"),
         "starred": ("starred", "folder,name")}
TAB_TITLE = re.compile(r"^(.+?) [-–—] Google (?:Docs|Sheets|Slides|Drawings|Drive)\b")  # Chrome: en dash
DOC = r"(?:doc|docs|document|sheet|spreadsheet|slides|deck|presentation|file)"
FIELDS = "files(id,name,mimeType,webViewLink,modifiedTime,modifiedByMeTime,owners(displayName))"
# the extra choice in "Which one should I download?": "all", "everything", "the whole folder" pick it
ALL = "all of it, everything, the whole folder"
WHOLE = r"(?:download|save) (?:this|that|the)(?: whole| entire| full)? (?:drive )?folder|(?:download|save) (?:it all|everything|" \
        r"all of (?:it|them)|all (?:the|these|those) files|the whole (?:thing|folder|lot))(?: from (?:this|that|the) folder)?"
SHARED = "files(id,name,mimeType,webViewLink,modifiedTime,sharedWithMeTime,owners(displayName),sharingUser(displayName,emailAddress))"


class Drive(GoogleSkill):
    group = "drive"
    does = ("Google Drive: finding files, what you edited lately, reading or summing up a Doc, Sheet or Slides, what "
            "people shared with you, downloading one off a Drive card; says newly shared files")
    every = 120
    phrases = ("find <name> in my drive", "what did I edit yesterday", "read the <name> doc",
               "summarise the <name> doc", "what's been shared with me", "open what <name> shared",
               "open the latest shared file", "summarise what <name> shared", "download the second one")
    gives = "a card of files (open one with open the second link), or the text read aloud"
    permission = "auto"
    checks = "searches Drive itself; a name it can't find there goes on to your own files"

    def __init__(self, jarvis):
        super().__init__(jarvis)
        self.found = []  # the files on the last card
        self.found_at = 0.0
        self._shared_since = self.last_seen()  # the newest sharedWithMeTime at the last poll (None until the first one)

    def patterns(self):
        return [
            (r"(?:find|search for|look for|look up|get|where(?:'s| is)) (?:the |my )?(.+?) (?:in|on|from) (?:my |the |"
             r"google )?drive|search (?:my |the |google )?drive for (?:the |my )?(.+)", self.find),
            (r"what (?:did|have) i (?:edit|edited|work on|worked on|change|changed|open|opened)(?: in (?:google )?drive|"
             r" in (?:my )?docs)? ?(yesterday|today|this week|lately|recently)?|(?:show |list )?(?:me )?(?:my )?"
             r"recent (?:google )?(?:docs|documents|drive files|files (?:in|on|from) (?:my |the |google )?drive|sheets)", self.recent),
            (r"what (?:docs|documents|sheets|google docs) (?:did|have) i (?:open|opened|edit|edited|work on|worked on|"
             r"change|changed) ?(yesterday|today|this week|lately|recently)?(?: in (?:google )?drive)?", self.recent),
            (r"what(?:'s| has| have| is) (?:been |people |anyone |someone )?shared with me(?: lately| recently| today| this "
             r"week)?|(?:show |list )?(?:me )?(?:the )?(?:files|docs|documents|sheets|things) (?:people |anyone )?shared "
             r"with me(?: lately| recently| today| this week)?|(?:did|has) (?:anyone|anybody|someone) shared? (?:anything|"
             r"a doc|a file|a sheet|a document)(?: with me)?(?: lately| recently| today)?|(?:show |list )?(?:me )?(?:my |the )?"
             r"(?:recent|recently|latest|new|newly) shared (?:files|docs|documents|sheets|things)|(?:check |see |tell me )?(?:what(?:'?s| is)|(?:is there )?"
             r"anything) new (?:on|in) (?:my |the |google )?drive(?: lately| recently| today| this week)?", self.shared),
            (r"open (?:what|whatever|the (?:doc|file|sheet|document|thing|one)(?: that)?) (.+?) (?:just )?shared(?: with "
             r"me)?|open (?:the )?(?:last |latest |newest |most recent |new )?(?:doc |file |sheet |document |thing |one )?"
             r"(?:that was |that's been |that got |i got |was |just )?shared with me(?: by (.+))?|open (?:the )?(?:last|"
             r"latest|newest|most recent|new) shared (?:doc|file|sheet|document|spreadsheet|thing|one)(?: from (.+))?",
             self.open_shared),
            (r"(read|summari[sz]e|sum up)(?: me)? (?:what|whatever|the (?:doc|file|sheet|document|thing|one)(?: that)?) "
             r"(.+?) (?:just )?shared(?: with me)?|(read|summari[sz]e|sum up)(?: me)? (?:the )?(?:last |latest |newest )?"
             r"(?:shared )?(?:doc|file|sheet|document|thing) (?:that was |that's been )?shared with me", self.read_shared),
            (r"(read|summari[sz]e|sum up)(?: me)? (?:the |my |our )?(.+?) %s(?: (?:from|in|on) (?:my |google )?drive)?"
             % DOC, self.read),
            (r"(?:download|save|get) (?:the |number )?%s(?: one| file| doc| sheet| link| result)?%s" % (NTH, FOLDER),
             self.download),
            (r"(?:download|save) (it|that|this)(?: one| file| doc| document| sheet| spreadsheet| slides| deck| pdf|"
             r" google (?:doc|sheet|slides))?(?: from (?:my |the |google )?drive)?%s" % FOLDER, self.download),
            (r"(?:download|save) (?:the |my )?(.+?) (?:from|in|off|on) (?:my |the |google )?drive%s" % FOLDER,
             self.download_named),
            (WHOLE + FOLDER, self.download_folder),
        ]

    def find(self, m):
        if not google.connected():
            return False  # the Drive website's search, as before Google was connected
        name = next(g for g in m.groups() if g).strip()
        name = re.sub(r"\s+%s$" % DOC, "", name, flags=re.I) or name
        files = self.search(name)
        if not files:
            self.say("Nothing in your Drive called %s." % name)
            return
        self._card(files, "Drive: %s" % name)
        top = files[0]
        self.say("%s. The top one is %s, a %s%s." % (
            "Found one" if len(files) == 1 else "Found %d" % len(files), top["name"], _kind(top),
            ", changed %s" % day_word(parse_time(top["modifiedTime"])) if top.get("modifiedTime") else ""))

    def recent(self, m):
        said = (m.group(1) or "lately").lower()
        now = time.time()
        midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        start, end = {"today": (midnight, now), "yesterday": (midnight - 86400, midnight),
                      "this week": (midnight - time.localtime(now).tm_wday * 86400, now)}.get(said, (now - 7 * 86400,
                                                                                                    now))
        drive = self.api("drive", "v3")
        got = google.run(drive.files().list(q="trashed=false and modifiedTime > '%s'" % rfc(start),
                                            orderBy="modifiedByMeTime desc", pageSize=25, fields=FIELDS))
        files = [f for f in got.get("files") or [] if f.get("modifiedByMeTime")
                 and start <= parse_time(f["modifiedByMeTime"]) < end]
        if not files:
            self.say("You didn't change anything in Drive %s." % ("lately" if said in ("lately", "recently") else said))
            return
        self._card(files, "Edited %s" % said)
        self.say("%d file%s %s. The latest: %s." % (len(files), "" if len(files) == 1 else "s",
                                                    "yesterday" if said == "yesterday" else "lately" if said in (
                                                        "lately", "recently") else said, files[0]["name"]))

    def read(self, m):
        verb, name = m.group(1).lower(), m.group(2).strip()
        if not google.connected() or re.search(r"\.\w{2,4}$", name) or name.lower() in ("this", "that", "it", "a"):
            return False  # "summarise resume.pdf", "summarise this document": not a Drive file by name
        files = [f for f in self.search(name, text=False) if f["mimeType"] in EXPORT]
        if not files:
            return False  # not in Drive: your own documents (skills/documents.py)
        self._read_file(verb, files[0])

    def _read_file(self, verb, f):
        drive = self.api("drive", "v3")
        data = google.run(drive.files().export(fileId=f["id"], mimeType=EXPORT[f["mimeType"]]))
        text = (data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data or "")).strip()
        if not text:
            self.say("%s is empty." % f["name"])
            return
        reading = self.j.skills.reading
        if verb == "read":
            reading.long(text, title=f["name"])
            return
        reading.text, reading.parts, reading.at = text, [], time.time()  # "read the rest" / "summarise it" next
        reading.summarise()

    def open_shared(self, m):
        name = next((g for g in m.groups() if g), None)
        f = self._shared_pick(name)
        if not f:
            self.say("Nothing's been shared with you%s this month." % (" by %s" % name if name else ""))
            return
        self.open_url(f.get("webViewLink") or "https://drive.google.com/drive/shared-with-me",
                      reply="Opening %s, from %s." % (f["name"], _who(f)))

    def read_shared(self, m):
        g = m.groups()
        verb, name = (g[0] or g[2]).lower(), g[1]
        f = self._shared_pick(name)
        if not f:
            self.say("Nothing's been shared with you%s this month." % (" by %s" % name if name else ""))
            return
        if f["mimeType"] not in EXPORT:
            self.say("%s is a %s, and I can only read Docs, Sheets and Slides. Say open what %s shared." % (
                f["name"], _kind(f), _who(f)))
            return
        self._read_file(verb, f)

    def _shared_pick(self, name=None):
        """The newest file shared with you in the last month, by `name` ("Rahul") when given."""
        files = self._shared_lately(time.time() - 30 * 86400)
        if name:
            want = name.lower().strip()
            files = [f for f in files if want in ("%s %s" % ((f.get("sharingUser") or {}).get("displayName") or "", (
                f.get("sharingUser") or {}).get("emailAddress") or "")).lower()]
        return files[0] if files else None

    def shared(self, m):
        files = self._shared_lately(time.time() - 7 * 86400)
        if not files:
            self.say("Nobody's shared anything with you this week.")
            return
        self._card(files, "Shared with you")
        f = files[0]
        self.say("%s this week. The latest: %s shared %s, %s." % (
            "One file" if len(files) == 1 else "%d files" % len(files), _who(f), f["name"],
            day_word(parse_time(f["sharedWithMeTime"]))))

    def poll(self):
        if not self.cfg("share_alerts", True):
            return
        files = self._shared_lately(None)
        newest = max((f["sharedWithMeTime"] for f in files), key=parse_time, default=None)
        if self._shared_since is None:
            self._shared_since = newest or rfc(time.time())
            self.keep_seen(self._shared_since)
            return
        new = [f for f in files if parse_time(f["sharedWithMeTime"]) > parse_time(self._shared_since)]
        if not new:
            return
        self._shared_since = newest
        self.keep_seen(newest)
        for f in reversed(new[:3]):  # oldest first
            line = "%s shared %s, a %s, with you." % (_who(f), f["name"], _kind(f))
            self.j.skills.proactive.tell("share", line, "%s shared it on Google Drive (%s). Say what's been shared "
                                         "with me for the week's." % (_who(f), (f.get("sharingUser") or {}).get(
                                             "emailAddress") or "someone"), card={
                "id": "drive-share-" + f["id"], "title": "Shared with you",
                "text": "```rows\nfile:%s | [%s](%s) | %s | %s\n```" % (
                    _badge(f), cell(f["name"]), f.get("webViewLink") or "", cell(_who(f)), _kind(f)),
                "choices": [{"label": "Open it", "do": "open the first link"}]})

    def _shared_lately(self, since):
        drive = self.api("drive", "v3")
        files = google.run(drive.files().list(q="sharedWithMe and trashed=false", orderBy="sharedWithMeTime desc",
                                              pageSize=20, fields=SHARED)).get("files") or []
        return [f for f in files if f.get("sharedWithMeTime") and (since is None or
                                                                   parse_time(f["sharedWithMeTime"]) >= since)]

    def search(self, name, text=True):
        """Files named like `name` (newest first), else (text=True) ones with it in their text."""
        drive = self.api("drive", "v3")
        safe = name.replace("\\", "").replace("'", "\\'")
        files = google.run(drive.files().list(q="trashed=false and name contains '%s'" % safe, pageSize=10,
                                              orderBy="modifiedTime desc", fields=FIELDS)).get("files") or []
        if not files and text:
            files = google.run(drive.files().list(q="trashed=false and fullText contains '%s'" % safe, pageSize=10,
                                                  fields=FIELDS)).get("files") or []
        return files

    def download(self, m):
        """"download the second one" from the last Drive card, into Downloads (or Documents / Desktop), never over a
        file there. Then it's "it" for the files skill: "rename it to budget", "move it to documents"."""
        word = m.group(1).lower()
        card = self.found and time.time() - self.found_at <= FRESH
        if word in ("it", "that", "this"):
            f = self._open_file(m.group(2))  # the Doc or Sheet you're looking at, or which one of a Drive folder
            if f:
                return self._save(f, m.group(2))
            if f is False:
                return
        if not card:
            return False  # no Drive card just now: someone else's "save the second one"
        n = ORDINALS.get(word) or (int(word) if word.isdigit() else 1 if len(self.found) == 1 else 0)
        if not n or abs(n) > len(self.found) and n != -1:
            if not n:
                self.say("There are %d on the card. Which one? Say download the first one, or the second." %
                         len(self.found))
                return
            self.say("There are only %d on the card." % len(self.found))
            return
        return self._save(self.found[n - 1 if n > 0 else -1], m.group(2))

    def download_named(self, m):
        """"download the budget sheet from drive": the best match in Drive, saved."""
        if not google.connected():
            return False
        name = re.sub(r"\s+%s$" % DOC, "", m.group(1).strip(), flags=re.I) or m.group(1)
        files = [f for f in self.search(name) if f["mimeType"] != "application/vnd.google-apps.folder"]
        if not files:
            self.say("Nothing in your Drive called %s." % name)
            return
        if len(files) > 1:
            self._card(files, "Drive: %s" % name)  # the rest stay on the card: "download the second one"
        self._save(files[0], m.group(2))

    def download_folder(self, m):
        """"download this whole folder" / "download everything": the Drive folder open in the browser, all of it."""
        f = self._open_file(m.group(1), whole=True)
        if f:  # a file, not a folder, is open: that file
            return self._save(f, m.group(1))
        if f is None:
            self.say("Open the Drive folder in Chrome first, then say download this folder.")

    def _open_file(self, where=None, whole=False):
        """The Drive file open in the front browser window (Chrome's tab link through JARVIS Link, else the Chrome or
        Firefox window title). None when no browser is on a Drive file; False when it is but the work account can't
        reach it, and the browser showing it was asked to download it with its own sign-in instead; also False when it
        is a Drive folder: what's in it is put on a card and you're asked which one to download."""
        page = chrome_link.page() or {}
        hit = FILE_LINK.search(page.get("url") or "")
        if hit and google.connected():
            try:
                return google.run(self.api("drive", "v3").files().get(
                    fileId=hit.group(1) or hit.group(2), fields="id,name,mimeType", supportsAllDrives=True))
            except google.GoogleError:
                pass  # another account's file (Chrome is the personal one): Chrome downloads it itself
        view = FOLDER_VIEW.search(page.get("url") or "")
        if view and google.connected():
            self._ask_which(VIEWS.get(view.group(1) or "my-drive") if not view.group(2) else (
                "'%s' in parents" % view.group(2), "folder,name"), TAB_TITLE.sub(r"\1", page.get("title") or "")
                or "Drive", where, whole=whole)
            return False
        if hit:
            self.j.executor.run("google-chrome %s" % shlex.quote(_export_link(page["url"], hit)),
                                reply="Downloading %s in Chrome." % (TAB_TITLE.sub(r"\1", page.get("title") or "")
                                                                     or "it"))
            return False
        win = next((w for w in reversed(desktop.windows()) if ("chrome" in w.wm_class or "firefox" in w.wm_class)
                    and TAB_TITLE.match(w.title or "")), None)
        if not win or not google.connected():
            return None
        name = TAB_TITLE.match(win.title).group(1).strip()
        if name.lower() in VIEWS:
            self._ask_which(VIEWS[name.lower()], name, where)
            return False
        exact = [f for f in self.search(name, text=False) if f["name"] == name]
        if exact and exact[0]["mimeType"] == "application/vnd.google-apps.folder" and re.search(r" [-–—] Google Drive", win.title):
            self._ask_which(("'%s' in parents" % exact[0]["id"], "folder,name"), name, where, whole=whole)
            return False
        return exact[0] if exact else None

    def _ask_which(self, view, title, where, depth=0, whole=False):
        """What's in a Drive folder (view: (query, order)) on a card, and "Which one should I download?". A folder
        picked is opened the same way; "download the fifth one" off the card works after too. "All" (or whole=True:
        "download this folder") saves the whole folder, its folders too."""
        query, order = view
        folder = re.match(r"'([\w-]+)' in parents$", query or "")
        folder = folder and folder.group(1) != "root" and folder.group(1)  # not all of My Drive
        if whole and folder:
            return self._save_folder(folder, title, where)
        got = google.run(self.api("drive", "v3").files().list(
            q="trashed=false" + (" and %s" % query if query else ""), orderBy=order, pageSize=50, fields=FIELDS))
        files = got.get("files") or []
        if not files:
            self.say("%s is empty." % title)
            return
        if len(files) == 1:  # nothing to choose: saved, or (a lone folder) looked into
            if files[0]["mimeType"] != "application/vnd.google-apps.folder":
                return self._save(files[0], where)
            if depth < 3:
                return self._ask_which(("'%s' in parents" % files[0]["id"], "folder,name"), files[0]["name"], where,
                                       depth + 1)
        self._card(files, title, limit=40)
        folders = sum(f["mimeType"] == "application/vnd.google-apps.folder" for f in files)
        what = and_list(x for x in ("%d file%s" % (len(files) - folders, "" if len(files) - folders == 1 else "s")
                                    if len(files) > folders else "", "%d folder%s" % (folders, "" if folders == 1
                                                                                     else "s") if folders else "") if x)
        picked = self.j.choose("%s has %s%s. Which one should I download%s?" % (
            title, what, " (the first 50)" if len(files) == 50 else "", ", or all of it" if folder else ""),
            [f["name"] for f in files] + ([ALL] if folder else []))
        if not picked:
            return
        if picked == ALL:
            return self._save_folder(folder, title, where)
        f = next(f for f in files if f["name"] == picked)
        if f["mimeType"] == "application/vnd.google-apps.folder" and depth < 3:
            return self._ask_which(("'%s' in parents" % f["id"], "folder,name"), f["name"], where, depth + 1)
        self._save(f, where)

    def _save(self, f, where):
        """Save Drive file `f` to Downloads (where: "documents" / "desktop"), Google's own files as Office files."""
        if f["mimeType"] == "application/vnd.google-apps.folder" or not _savable(f):
            self.say("%s is a %s, I can't download that." % (f["name"], _kind(f)))
            return
        folder = _place(where)
        path = self._write(f, folder)
        remember([path])  # "open it", "rename it to ...", "move it to documents"
        shown = path.replace(HOME, "~")
        self.j.show({"id": "drive-saved", "title": "Saved to %s" % os.path.basename(folder), "text": "- %s" % shown,
                     "choices": [{"label": "Open it", "do": "open file %s" % shown}]})
        self.say(["Saved %s to %s." % (os.path.basename(path), os.path.basename(folder)),
                  "Done, %s is in %s." % (os.path.basename(path), os.path.basename(folder))])

    def _write(self, f, folder):
        """Drive file `f` written into `folder` under a free name; its path."""
        drive = self.api("drive", "v3")
        mime, ext = OFFICE.get(f["mimeType"], (None, ""))
        # shortcut: the whole file in memory, fine for documents and photos; stream with MediaIoBaseDownload for videos
        data = google.run(drive.files().export(fileId=f["id"], mimeType=mime) if mime else
                          drive.files().get_media(fileId=f["id"]))
        os.makedirs(folder, exist_ok=True)
        name = _safe_name(f["name"]) or "drive file"
        path = fileops.free_name(os.path.join(folder, name if name.lower().endswith(ext) else name + ext))
        with open(path, "wb") as out:
            out.write(data if isinstance(data, bytes) else str(data or "").encode())
        return path

    def _save_folder(self, folder_id, title, where):
        """Drive folder `folder_id` and everything under it into Downloads/<title>/, its folders kept, in the
        background (a dataset can be hundreds of photos); said when it starts and when it's done."""
        files, skipped = [], 0
        todo = [(folder_id, "")]
        while todo:  # every file under it, with its folder path
            parent, sub = todo.pop()
            for f in self._children(parent):
                if f["mimeType"] == "application/vnd.google-apps.folder":
                    todo.append((f["id"], os.path.join(sub, _safe_name(f["name"]) or "folder")))
                elif _savable(f):
                    files.append((sub, f))
                else:
                    skipped += 1  # Forms, Sites, shortcuts: nothing to download
        if not files:
            self.say("%s has nothing I can download." % title)
            return
        root = fileops.free_name(os.path.join(_place(where), _safe_name(title) or "Drive folder"))
        self.say("Downloading %d file%s from %s to %s. I'll tell you when it's done." % (
            len(files), "" if len(files) == 1 else "s", title, os.path.basename(os.path.dirname(root))))

        def go():
            failed = []
            for sub, f in files:
                try:
                    self._write(f, os.path.join(root, sub))
                except (google.GoogleError, OSError) as e:
                    failed.append(f["name"])
                    print("[drive] download %s failed: %r" % (f["name"], e))
            got = len(files) - len(failed)
            shown = root.replace(HOME, "~")
            self.j.show({"id": "drive-saved", "title": "Saved to %s" % os.path.basename(os.path.dirname(root)),
                         "text": "- %s (%d file%s)" % (shown, got, "" if got == 1 else "s"),
                         "choices": [{"label": "Open it", "do": "open file %s" % shown}]})
            line = "Done, %s is in %s, %d file%s." % (os.path.basename(root), os.path.basename(os.path.dirname(root)),
                                                      got, "" if got == 1 else "s")
            if failed:
                line += " %d didn't download, the first was %s." % (len(failed), failed[0])
            if skipped:
                line += " %d Google form%s or shortcut%s had nothing to download." % ((skipped,) + (
                    ("s", "s") if skipped > 1 else ("", "")))
            remember([root])  # "open it"
            self.j.inbox.put(("say", line))

        threading.Thread(target=go, daemon=True, name="drive-download").start()

    def _children(self, parent):
        """Everything directly in Drive folder `parent`, all pages."""
        out, token = [], None
        while True:
            got = google.run(self.api("drive", "v3").files().list(
                q="trashed=false and '%s' in parents" % parent, pageSize=1000, pageToken=token, fields="nextPageToken,"
                + FIELDS, supportsAllDrives=True, includeItemsFromAllDrives=True))
            out += got.get("files") or []
            token = got.get("nextPageToken")
            if not token:
                return out

    def _card(self, files, title, limit=10):
        self.found, self.found_at = files, time.time()
        rows = []
        for f in files[:limit]:
            at = parse_time(f["modifiedTime"]) if f.get("modifiedTime") else None
            owner = ((f.get("owners") or [{}])[0]).get("displayName")
            rows.append("file:%s | [%s](%s) | %s | %s" % (
                _badge(f), cell(f["name"]), f.get("webViewLink") or "", cell(" · ".join(x for x in (_kind(f), owner)
                                                                                         if x)),
                "" if at is None else clock(at) if day_word(at) == "today" else day_word(at)))
        self.j.show({"id": "drive", "title": title, "text": "```rows\n%s\n```" % "\n".join(rows),
                     "items": ["open link number %d" % i for i in range(1, len(rows) + 1)]})  # a link per row


def _export_link(url, hit):
    """The link that downloads the Google file in `url` as an Office file (or as it is), in the browser itself."""
    fid = hit.group(1) or hit.group(2)
    for kind, tail in (("document", "export?format=docx"), ("spreadsheets", "export?format=xlsx"),
                       ("presentation", "export/pptx"), ("drawings", "export/pdf")):
        if "/%s/" % kind in url:
            return url[:hit.end()] + "/" + tail
    return "https://drive.google.com/uc?export=download&id=%s" % fid


def _badge(f):
    """The file-type badge: doc, sheet, slides, pdf, folder, else the name's own extension."""
    kind = _kind(f).lower()
    ext = os.path.splitext(f.get("name", ""))[1][1:].lower()
    return kind if kind != "file" else ext if ext.isalnum() and len(ext) <= 5 else "file"


def _savable(f):
    """Not Google's own kind that can't be a file (a Form, a Site, a shortcut)."""
    return not f["mimeType"].startswith("application/vnd.google-apps.") or f["mimeType"] in OFFICE


def _place(where):
    """~/Downloads, or Documents / Desktop when said."""
    return os.path.join(HOME, {"documents": "Documents", "desktop": "Desktop"}.get((where or "").lower(), "Downloads"))


def _safe_name(name):
    """A Drive name as one file name: no slashes, no leading dots (no "..", no hidden files)."""
    return os.path.basename(name.replace("/", "-")).lstrip(".")


def _kind(f):
    mime = f.get("mimeType", "")
    return next((v for k, v in KINDS.items() if k in mime), "file")


def _who(f):
    u = f.get("sharingUser") or {}
    return first_name(person(u.get("displayName"), u.get("emailAddress"))) if u else "Someone"
