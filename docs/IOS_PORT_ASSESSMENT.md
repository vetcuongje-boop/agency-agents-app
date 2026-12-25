# Đánh giá port sang iOS (Dopamine / roothide, iOS 16.3)

> Tài liệu đánh giá nội bộ — không phải tài liệu upstream. Repo này là
> Tauri 2 (Rust) + SvelteKit 5 cho macOS/Windows/Linux.

## TL;DR

- **Port được phần lõi (~80% logic Rust)**, nhưng **không port nguyên vẹn
  100% từng nút desktop** lên iOS — một số tính năng desktop vô nghĩa/không
  tồn tại trên iOS và phải thay bằng tương đương.
- **Không làm dạng tweak inject** (dylib Logos/ElleKit tiêm vào
  SpringBoard/app khác). Dạng đúng là **iOS app đóng gói `.deb`
  rootless/roothide** (cài qua Sileo/Zebra) — vẫn được gọi là "tweak"
  theo nghĩa jailbreak thông thường, chạy như app riêng, mở được quyền
  filesystem/spawn mà sandbox iOS cấm.
- **Repo không có AI runtime** — kể cả trên desktop. README ghi rõ:
  *"Not an agent runtime. The app installs personas into other tools; it
  does not execute them."* và *"Not a shell command bridge."*
  Muốn "dùng full agent & AI" trên iPhone phải **viết thêm lớp mới**
  (cloud API chat, hoặc bridge SSH/Git sang máy khác), không có sẵn để port.
- Build bắt buộc trên **Mac + Xcode** (Tauri iOS + ký IPA/.deb). Môi trường
  Linux không build/chạy thử được target `aarch64-apple-ios`.

## Repo hiện tại gồm những gì

| Phần | Quy mô | Bản chất |
|---|---|---|
| Rust backend (`src-tauri/src`) | ~14.200 dòng | catalog (`corpus/` 2.700), render (`render/` 950), install+ledger+reconcile (`install/` 1.950), GitHub (`github/` 2.400), settings/updater, types/registry |
| Frontend Svelte 5 (`src/`) | ~14.400 dòng | 3-pane desktop workspace, Dashboard, Tools, Teams, Projects, Settings (tiếng Anh + 11 locale) |
| Corpus đóng gói | 282 file `.md`, 4,6 MB | catalog agent persona theo division, dùng offline |
| Registry | `src-tauri/data/tools.json` | 17 tool, 8 format render được hỗ trợ cài đặt thật |

App **không gọi OpenAI/Anthropic/Gemini, không có chat, không chạy agent**.
"Install agent" = render file persona (`.md`/`.toml`/...) ghi vào
`~/.claude/agents/`, `~/.codex/agents/`, `.cursor/rules/`... của các CLI
tool chạy trên máy đó. Tauri IPC gồm ~36 command đã đăng ký trong
`src-tauri/src/lib.rs`.

## Đánh giá từng tính năng khi sang iOS

### ✅ Port gần như nguyên vẹn

- **Catalog offline + browse/search/filter/detail**: corpus parse
  (`serde_yaml` frontmatter), index `corpus_list`/`corpus_get`/`corpus_categories`
  là Rust thuần, không phụ thuộc OS.
- **Render engine** (`render/mod.rs`): biến đổi chuỗi xác định theo format
  (`identity` cho Claude Code/Copilot, `codex-toml`, `gemini-md`, `qwen-md`,
  `cursor-mdc`, `opencode-md`, `skill-md`...). Phần dễ port nhất, có test
  byte-parity với upstream `convert.sh`.
- **Install ledger + reconcile + backup/drift**: logic hash thuần ở `install/mod.rs`.
- **Teams/Runbooks/Agentfile, Settings, Dashboard, i18n**: logic và stores
  frontend tái sử dụng được.
- **GitHub**: Device Flow, star/watch/issue, cache (`github/`), corpus
  refresh qua `codeload.github.com` tar.gz — `reqwest` + rustls chạy trên iOS.
- **Frontend stores/types** (`src/lib/stores/*`): phần lớn giữ được.

### ⚠️ Port được nhưng phải sửa/thay thế

- **Đường dẫn**: code trộn hai cách —
  - `corpus::app_data_dir()` dùng Tauri path resolver (đúng cho iOS).
  - `state::resolve_app_data_dir()` dùng `dirs::data_dir()` và
    `install::home()` dùng `dirs::home_dir()` — giả định desktop. Trên iOS
    sandbox, `home_dir()` là container của app, **không phải** `/var/mobile`.
    Cần lớp trừu tượng `Paths` với `cfg(target_os = "ios")` + phát hiện
    jailbreak (`/var/jb`, đường dẫn roothide ngẫu nhiên).
- **Keychain/GitHub token**: crate `keyring` đang khai báo `apple-native`
  vô điều kiện cho mọi target (kể cả iOS) và batch-read `SecItem` chỉ có
  `cfg(target_os = "macos")`. Trên iOS cần backend Keychain qua
  Security framework + entitlement; bản `.deb` không sandbox thì phải
  kiểm tra thực tế quyền đọc/ghi keychain. Trait `KeychainSlot` sẵn có
  trong `github/auth.rs` giúp thay backend mà không sửa phần còn lại.
- **Dialog chọn file/thư mục** (`tauri-plugin-dialog` ở CatalogFirstRun,
  Teams, ToolsView, projects store): trên iOS không có picker thư mục
  kiểu desktop. Thay bằng: nhập path dạng text (bản jailbreak), hoặc
  document picker/share sheet (bản thường).
- **Export/import Agentfile**: logic giữ nguyên, chỉ thay nút lưu/mở
  file bằng share sheet / Files / nhập path.
- **UI desktop**: cửa sổ 1100×720 (min 800×500), 3-pane, OS menu,
  TitlebarControls kéo-thả/min/max/close, ResizeHandle, hover chuột.
  Cần responsive redesign cho màn hình điện thoại (một cột, bottom/tab
  navigation, sheet thay modal) — sửa phần lớn component, giữ stores.

### ❌ Không port được / vô nghĩa trên iOS

- **macOS menu bar + vibrancy** (`window-vibrancy`, `security-framework`
  trong `[target.'cfg(target_os = "macos")']` ở `Cargo.toml`/`lib.rs`).
- **Window-state plugin** (lưu kích thước/vị trí cửa sổ) — iOS full-screen.
- **Updater** (`tauri-plugin-updater`, ~1.260 dòng trong
  `commands/updater.rs`): cơ chế thay file `.dmg`/`.app` không tồn tại
  trên iOS. Thay bằng cập nhật qua repo Sileo (bản `.deb`) hoặc nâng
  version IPA thủ công.
- **Detect version tool bằng spawn CLI** (`tool_versions` chạy
  `claude --version`, `codex --version`... theo `tools.json`): iOS stock
  không có binary, không PATH, cấm fork/exec. Bản jailbreak có thể trỏ
  `/var/jb/usr/bin/...` nhưng thực tế các CLI đó gần như chắc chắn không
  có trên máy.
- **`reveal_path`** (`open`/`explorer`/`xdg-open`): trên iOS không có
  Finder. Thay bằng copy path / share.
- **Project picker** chọn thư mục dự án trên Desktop: không có khái niệm
  này ngoài sandbox (chỉ giải quyết được nhờ quyền jailbreak + nhập path).
- **Ý nghĩa của "install"**: ghi `~/.claude/agents/*.md` chỉ có ý nghĩa
  khi trên cùng máy có Claude Code/Codex/Cursor... chạy. iPhone stock
  không có; iPhone jailbreak cũng không cài được các tool đó một cách
  thực tế (xem mục AI bên dưới).

## Vì sao không làm tweak inject?

Tweak tiêm dylib (`MobileSubstrate`/ElleKit + Logos) vào tiến trình của
app khác/SpringBoard: không có `UIApplicationMain`, không có vòng đời
app/bundle tài nguyên riêng, và Tauri/Wry cần một host app để chứa
`WKWebView`. Nhồi Tauri vào SpringBoard là không khả thi thực tế
(đụng UI hệ thống, dễ crash máy).

Thay vào đó, **đóng gói app thành `.deb` rootless** là cách chính thống
của hệ jailbreak hiện đại:

- Dopamine (rootless) dùng architecture `iphoneos-arm64`, thư mục gốc
  `/var/jb` (vd `/var/jb/Applications/<App>.app`), cài qua Sileo/Zebra,
  chạy `uicache` để hiện icon SpringBoard.
- Roothide dùng đường dẫn ngẫu nhiên (khác `/var/jb` cổ điển theo từng
  máy) để ẩn jailbreak — app ghi trong thư mục riêng của mình thì cả hai
  nền tảng đều chạy; nếu ghi ra `/var/mobile/.claude`... thì phải xử lý
  theo từng bootstrap và test trên máy thật.
- Quyền jailbreak gỡ sandbox cho app `.deb` (đúng entitlement/packaging):
  đọc/ghi filesystem thật, spawn process ở `/var/jb/usr/bin`, chọn
  project path tùy ý. Đây là phần "full tính năng" mà IPA sideload
  thường (AltStore/SideStore, chứng chỉ free) **không** có.

## "Full tính năng agent và AI" thì sao?

Repo gốc là *installer* cho các CLI coding-tool trên máy tính
(Claude Code, Codex, Gemini CLI, Cursor...). Trên iPhone, để agent
**chạy thật** phải chọn một trong ba hướng — đều là tính năng mới,
không phải port:

1. **Cloud API chat (khuyến nghị)**: thêm module AI mới — chọn agent →
   lấy body persona làm system prompt → gọi Anthropic/OpenAI/Gemini/
   OpenRouter streaming bằng chính `reqwest`+rustls đã có, API key lưu
   Keychain (tận dụng pattern `KeychainSlot`). UI chat mới hoàn toàn.
   Chạy tốt trên mọi iPhone, kể cả máy đời cũ.
2. **Bridge sang máy tính**: điện thoại là control panel — render và
   đẩy file agent qua SSH/Git (có OpenSSH trên máy jailbreak) tới
   Mac/PC đang chạy Claude Code/Codex thật. Đúng triết lý gốc của repo.
3. **Chạy CLI/local LLM ngay trên máy — không khuyến nghị**:
   Claude Code/Codex là Node app cần Node mới + RAM lớn, không có bản
   iOS chính thức; local LLM (`llama.cpp`, GGUF Q4 1–3B) trên A12/4 GB
   RAM (nếu máy là Xs Max) chạy được nhưng chậm/nóng, MLX không hợp
   A12. Đây là giới hạn phần cứng/nền tảng, không phải giới hạn code.

## Kiến trúc đề xuất

1. **Giữ Rust core**, bọc các điểm chạm OS sau trait: `Paths`
   (home/data/project), `ProcessRunner` (spawn version-check),
   `KeychainSlot` (đã có sẵn), `FilePicker`. Mặc định desktop giữ
   nguyên; thêm nhánh `cfg(target_os = "ios")`.
2. **`tauri ios init`** (hiện chưa có `src-tauri/gen/apple` — dù đã có
   sẵn `#[cfg_attr(mobile, tauri::mobile_entry_point)]` trong `lib.rs`
   và icon iOS từ template Tauri). Bỏ/gate các plugin desktop:
   updater, window-state; kiểm tra tương thích iOS của dialog/opener.
3. **Frontend responsive**: một cột trên điện thoại, giữ nguyên stores;
   thay dialog bằng path-input (JB) / picker (thường), thay reveal bằng
   copy/share, ẩn Tools-version panel khi không spawn được.
4. **Đóng gói hai kênh**: IPA để test nhanh khi sideload (catalog/GitHub/
   AI-cloud chạy được, install-to-tool bị sandbox — tắt tính năng này),
   và `.deb` rootless+roothide cho Dopamine (mở full filesystem).
5. **Module AI mới ở Phase 3** nếu muốn agent chạy thật trên điện thoại.

## Lộ trình gợi ý

| Phase | Việc | Rủi ro chính |
|---|---|---|
| 0 — Spike | `tauri ios init` trên Mac, app mở được trên máy thật, hiển thị catalog offline | plugin desktop không compile cho iOS target |
| 1 — Core | Paths/Keychain abstraction, tắt updater/window-state/version-probe trên iOS, responsive UI cho catalog/settings/GitHub | keychain entitlement khi sideload |
| 2 — Đóng gói | `.deb` rootless/roothide cài Dopamine, test ghi file ngoài sandbox, project path tự nhập | khác biệt đường dẫn roothide theo máy |
| 3 — AI (mới) | Cloud chat theo persona + streaming + lưu API key | thiết kế UX chat, chi phí API của người dùng |

## Kết luận

- "Port đầy đủ 100% như desktop dạng tweak inject": **không**.
- "Port phần lõi + đóng `.deb` Dopamine/roothide dùng như app riêng,
  đầy đủ catalog/render/install/GitHub trong giới hạn iOS": **có**,
  với các thay thế tương đương cho nút desktop vô nghĩa.
- "Dùng full agent & AI chạy ngay trên iPhone": repo không có sẵn —
  cần thêm lớp cloud-API (thực tế nhất) hoặc bridge SSH/Git; chạy
  Claude Code/local LLM nặng trên máy đời A11/A12 là không thực tế.

---

## Cập nhật: quyết định thực thi trên iPhone Xs Max (iOS 16.3, Dopamine-roothide)

Thiết bị đích đã chốt: **iPhone Xs Max** (A12 Bionic, 4 GB RAM), iOS 16.3,
Dopamine-roothide. Hướng đã chọn: **agent chạy thật trên máy iOS**, không
dùng hướng bridge SSH sang máy tính.

### Đã triển khai trong branch này

- **`src-tauri/src/platform/`** — lớp capability theo nền tảng:
  phát hiện jailbreak (marker `/.roothide`, `/var/jb` rootless,
  MobileSubstrate rootful), home thật `/var/mobile` khi không sandbox,
  thư mục binary Procursus (`/var/jb/usr/bin`... + canonicalize tiền tố
  ngẫu nhiên của roothide), resolve binary theo tên trần (không nhận path).
- **`src-tauri/src/agent/`** — engine agent chạy trên máy:
  - Session gắn persona trong catalog (body `.md` → system prompt) +
    provider + workspace (`<app_data>/agent-workspace` mặc định).
  - Vòng lặp tool-calling tối đa 8 bước: `list_files`, `read_file`,
    `write_file` (giới hạn 64 KB), `run_command` khi máy có shell.
  - Guardrail: mọi path bị chặn nếu thoát khỏi allowed roots (workspace,
    app-data, và `/var/mobile` chỉ trên iOS jailbreak) kể cả qua symlink
    hay `..`; `run_command` nhận argv array (không có shell string),
    binary resolve từ binary dirs, env trống + `PATH` cố định, timeout
    15 giây, cap output 32 KB, stdin đóng.
  - Provider: OpenAI-compatible (OpenAI/OpenRouter/LM Studio LAN...),
    Anthropic Messages API; API key lưu keychain qua `KeychainSlot`
    sẵn có, frontend không bao giờ đọc lại được key.
  - Mọi lần send qua cổng paranoid-mode (`require_network("agent_chat")`).
  - Session persist ở `<app_data>/agent-sessions.json`; trace tool được
    trả về UI để hiển thị từng bước agent đã làm.
- **Frontend**: mục nav "Agent (on-device)" + màn hình chat một cột
  (persona/provider/model/base-URL/key, trạng thái jailbreak/shell,
  transcript, tool-trace mở rộng được) — chạy tốt cả trên desktop để
  test engine trước khi build iOS.
- **Local LLM**: `LocalLlamaProvider` hiện là stub báo lỗi rõ ràng,
  sau cargo feature `llama` (đã khai báo, chưa link llama.cpp).

### Giới hạn phần cứng XSM cần biết trước

- Inference hiện tại qua cloud API (agent điều khiển tool trên máy,
  model suy luận ở cloud). Đây là cách duy nhất hôm nay để agent đủ
  thông minh chạy tool-calling ổn định.
- Local LLM sau này (llama.cpp + Metal): A12/4 GB RAM, app bị jetsam
  giới hạn vài GB — trần thực tế là model GGUF Q4 1.5–3B, context
  2–4k, tốc độ vài token/giây, nóng máy. Đủ cho tác vụ agent ngắn,
  không thay được model cloud cho việc viết code dài.
- Chạy Claude Code/Codex CLI ngay trên iOS: không khả thi (Node app,
  không có bản iOS); `run_command` trên máy jailbreak dùng các binary
  Procursus thật (git, ls, cat...) thay thế vai trò "đôi tay" đó.

### Bước còn lại trên Mac (chưa làm được trong sandbox Linux này)

1. `cargo test --manifest-path src-tauri/Cargo.toml --lib` trên máy dev
   (sandbox hiện tại không có `cargo`).
2. `npm run tauri ios init` → tạo `src-tauri/gen/apple`; gate các plugin
   desktop-only (updater, window-state, menu macOS) bằng `cfg(mobile)`
   trong `lib.rs`; cấu hình capability cho mobile.
3. Build IPA test qua Xcode/sideload (catalog + agent cloud chạy được,
   shell/file ngoài sandbox bị giới hạn đúng như `agent_device_info`
   báo `shellAvailable=false`).
4. Đóng gói `.deb` rootless/roothide (Theos `package_type = application`
   hoặc dpkg thủ công, arch `iphoneos-arm64`, cài qua Sileo/Zebra trên
   Dopamine-roothide của XSM) để mở full quyền filesystem + Procursus.
5. Phase 2 (tuỳ chọn): vendor llama.cpp sau feature `llama`, tải model
   GGUF trong app, đổi provider sang local khi máy đủ dư dả.

---

## Không có Mac: build bằng GitHub Actions

Workflow `.github/workflows/ios-build.yml` chạy trên runner macOS của
GitHub mỗi khi push lên nhánh `arena/**` (hoặc bấm chạy thủ công):
cài Rust target `aarch64-apple-ios`, `tauri ios init`, build unsigned,
ký ad-hoc bằng `tools/ios/AgencyAgents.entitlements.plist`
(`platform-application` + `no-sandbox`), rồi đóng gói bằng
`tools/ios/package_deb.py` (stdlib-only, không cần dpkg/Theos trên
runner):

- **`.deb` rootless** (`iphoneos-arm64`, `/var/jb/Applications/...`,
  postinst chạy `uicache`) — cài trên Dopamine/dopamine-roothide của
  XSM qua Filza (mở file .deb bằng Filza → Install) hoặc Sileo. Không
  cần chứng chỉ Apple nào hết. Roothide phải dựa vào patcher tương
  thích rootless của chính nó để đổi tiền tố bootstrap.
- **`.ipa`** ad-hoc — phương án dự phòng để sideload.

Người dùng tải artifact ở tab **Actions** của repo fork (run gần nhất →
mục Artifacts), chuyển file `.deb` vào iPhone (Safari → Files, AirDrop
từ máy khác, hoặc `scp` qua SSH khi đã cài OpenSSH) rồi cài như trên.

Lưu ý đã xử lý trong code cho mobile build: plugin updater/
window-state được gate `cfg(not(target_os = "ios"))` cả ở Cargo.toml
(deps), `lib.rs` (đăng ký) lẫn backend (stub báo lỗi rõ ràng thay vì
thiếu command); capabilities bị cắt permission desktop-only trong CI.

### Máy build thay thế ngoài GitHub: Codemagic

Khi cả 4 pool macOS chuẩn của GitHub (latest/arm64-15, 15-intel, 26, 14)
đều bị hủy vì hết runner, `codemagic.yaml` ở root repo là cấu hình
tương đương cho **Codemagic** (Mac mini M2 cloud, có gói free):

1. Đăng nhập https://codemagic.io bằng GitHub.
2. **Add application** → chọn repo này → nhánh
   `arena/f210d9db-agency-agents-app` → Codemagic tự đọc
   `codemagic.yaml`.
3. **Start build** → tải file `.deb`/`.ipa` ở artifacts của build.

Các bước build/sign/đóng gói trong `codemagic.yaml` giống hệt workflow
GitHub Actions, chỉ khác máy chạy.

---

## Bản no-build (Python) — cài thẳng trên iOS jailbreak, không cần Mac/CI

Ánh xạ cho trường hợp chỉ có iPhone (XSM, Dopamine-roothide, iOS 16.3):
`tools/ios/python-agent/agency_agents_server.py` là engine port từ bản
Rust (catalog 282 agent, render đủ 8 format byte-parity, install ledger,
agent tool-loop chạy lệnh/file ngay trên máy) viết bằng **Python thư
viện chuẩn**; `web/index.html` là UI tĩnh đi kèm. `tools/ios/package_python_deb.py`
đóng gói chúng (chỉ sao chép file, không biên dịch) thành `.deb`
rootless chứa:

- server + web UI + corpus tại `/var/jb/usr/share/agency-agents/`,
- lệnh `agency-agents` trong `/var/jb/usr/bin/`,
- LaunchDaemon `com.zerologic.agency-agents` tự chạy server ở
  `http://127.0.0.1:4787/` mỗi khi khởi động máy (log ở
  `/tmp/agency-agents.log`).

Cài đặt trên máy: tải file `.deb` từ GitHub Release → mở bằng **Sileo**
(tự kéo Procursus `python3` theo Depends) → mở Safari vào
`http://127.0.0.1:4787/` → Chia sẻ → **Thêm vào Màn hình chính** để có
icon như app. Tự kiểm thử: `python3 tools/ios/python-agent/selftest.py`
(14 test). Giới hạn so với bản Tauri: UI là web riêng tối giản hơn,
shell tool chỉ dùng được binary Procursus có sẵn trên máy, inference
vẫn qua cloud API (local llama.cpp vẫn là Phase 2). Chưa được kiểm
chứng trên thiết bị thật — điểm cần xác nhận trên XSM: đường dẫn
`/var/jb/usr/bin/python3` dưới roothide và việc launchd nạp daemon.

**0.3.4:** daemon không còn trỏ thẳng `/var/jb/usr/bin/python3` trong
plist (đường dẫn đó có thể khác dưới roothide) mà qua wrapper
`agency-agents-daemon` tự dò python3 theo tiền tố bootstrap thực tế
(symlink `/var/jb` → prefix ngẫu nhiên của roothide, PATH, `/usr/bin`).
Nếu trang `127.0.0.1:4787` không mở sau khi cài: gõ đủ
`http://127.0.0.1:4787/` (thiếu `:4787` Safari sẽ báo không hiển thị
URL), khởi động lại máy + jailbreak lại bằng Dopamine (không chỉ
respring) để launchd nạp daemon, và xem `/tmp/agency-agents.err.log`.

**0.3.5 — roothide-native + icon màn hình chính:** Sileo trên Dopamine
roothide từ chối gói `iphoneos-arm64` kiểu rootless (hiện "Not Updated …
Convert") vì nó chỉ nhận gói native: `Architecture: iphoneos-arm64e` với
layout rootful-style (`usr/…`, `Library/…`, không tiền tố `/var/jb`) để
dpkg của roothide chuyển vào jbroot ngẫu nhiên. Từ 0.3.5,
`package_python_deb.py --arch iphoneos-arm64e` đóng gói đúng chuẩn này
(mặc định; `--arch iphoneos-arm64` vẫn cho bản rootless cũ). Postinst tự
dò jbroot thật trên máy (lệnh `jbroot` của libroothide → symlink
`/var/jb` → `/var/jb`) rồi điền vào plist daemon mẫu (`@JBROOT@`), tạo
WebClip "Agency Agents" tại `/var/mobile/Library/WebClips/…` (icon
`landing/apple-touch-icon.png`, mở toàn màn hình
`http://127.0.0.1:4787/`) và respring để icon hiện ngay; prerm gỡ cả
daemon lẫn WebClip. Wrapper daemon cũng được nâng lên tự suy ra thư mục
gốc từ vị trí của chính nó (`$0` → `usr/share/agency-agents`) trước khi
dò theo PATH/`jbroot`, nên không phụ thuộc một tiền tố cứng nào. Nâng
cấp từ bản arm64 cũ: gỡ bản cũ trước rồi cài bản `-arm64e.deb`.
