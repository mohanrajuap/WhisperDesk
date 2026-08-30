# WhisperDesk — Premium Desktop GUI Redesign Specification

## 1. Concept & Vision

WhisperDesk is a world-class offline AI answering assistant for Windows. The redesign transforms it from an engineer-oriented utility into a premium AI workspace — the kind of product you'd expect from Linear, Raycast, or Arc, but for voice-driven AI conversations. The experience should feel calm, intelligent, and polished: a dark canvas where your words and AI responses breathe, with subtle visual cues that communicate state without distraction.

The emotional tone: **focused intelligence**. Not flashy, not cold — refined and purposeful.

---

## 2. Design Language

### Aesthetic Direction
**Dark workspace aesthetic** — inspired by premium developer tools and AI chat products. Deep charcoal backgrounds with subtle surface elevation, soft borders that catch light without shouting, and carefully rationed accent colors. Nothing neon or cyberpunk. Nothing glassmorphic or gradient-heavy.

Reference: Linear's dark mode × Raycast's spatial elegance × Claude's conversational warmth.

### Color Palette

| Role | Token | Hex | Usage |
|------|-------|-----|-------|
| Background | `--bg` | `#0C0E14` | App canvas |
| Surface 1 | `--surface` | `#13161F` | Cards, panels |
| Surface 2 | `--surface2` | `#1A1E2A` | Inputs, dropdowns |
| Surface 3 | `--surface3` | `#212636` | Hover states, selected |
| Border | `--border` | `rgba(255,255,255,0.07)` | Subtle separators |
| Border strong | `--border2` | `rgba(255,255,255,0.13)` | Active borders |
| Text primary | `--text` | `#E8ECF4` | Main text |
| Text secondary | `--muted` | `#8B93A7` | Labels, metadata |
| Text faint | `--faint` | `#565D70` | Placeholders, disabled |
| Accent primary | `--accent` | `#7C6FFF` | Brand, CTAs, active states |
| Accent glow | `--accent-glow` | `rgba(124,111,255,0.25)` | Accent backgrounds |
| Accent secondary | `--accent2` | `#6366F1` | Gradients, secondary accents |
| Green (success) | `--green` | `#22C55E` | Ready, connected |
| Green glow | `--green-glow` | `rgba(34,197,94,0.15)` | Ready backgrounds |
| Red (recording) | `--red` | `#EF4444` | Recording, errors, muted |
| Red glow | `--red-glow` | `rgba(239,68,68,0.15)` | Recording backgrounds |
| Blue (processing) | `--blue` | `#3B82F6` | Processing, text mode |
| Amber (warning) | `--amber` | `#F59E0B` | Warnings, processing state |

### Typography

Font family: **"Segoe UI Variable"** (Windows 11 system font) with fallback to **"Segoe UI"** for older Windows.

| Level | Size | Weight | Line-height | Usage |
|-------|------|--------|-------------|-------|
| Display | 28px | 700 | 1.2 | Main status label |
| Heading 1 | 18px | 600 | 1.3 | Section headers |
| Heading 2 | 14px | 600 | 1.4 | Subsection labels |
| Body | 14px | 400 | 1.6 | Conversation text |
| Body small | 13px | 400 | 1.5 | Secondary prose |
| Caption | 11px | 500 | 1.4 | Metadata, badges |
| Mono | 13px | 400 | 1.5 | Code blocks |

### Spatial System

Base unit: **4px**. All spacing is multiples of 4.

| Token | Value | Usage |
|-------|-------|-------|
| `--space-1` | 4px | Tight internal padding |
| `--space-2` | 8px | Standard padding |
| `--space-3` | 12px | Card padding |
| `--space-4` | 16px | Section padding |
| `--space-5` | 20px | Major section gaps |
| `--space-6` | 24px | Panel padding |
| `--space-8` | 32px | Page margins |

### Border Radius

| Token | Value | Usage |
|-------|-------|-------|
| `--radius-sm` | 6px | Buttons, inputs |
| `--radius-md` | 10px | Cards, panels |
| `--radius-lg` | 14px | Modal dialogs |
| `--radius-full` | 9999px | Pills, badges |

### Motion Philosophy

All animations serve **state communication**, never decoration.

- **Fast by default**: 150ms for micro-interactions (button hovers, focus states)
- **Medium for panels**: 200ms for sidebar collapse, panel transitions
- **Slow for emphasis**: 300ms for mode changes, status transitions
- **Easing**: `cubic-bezier(0.16, 1, 0.3, 1)` (ease-out-expo) for enters; `cubic-bezier(0.4, 0, 0.2, 1)` for exits
- **Reduced motion**: All animations collapse to instant when `prefers-reduced-motion: reduce`

### Visual Assets

- **Icons**: Custom inline SVG — geometric, minimal, consistent 1.5px stroke weight. No emoji in the actual UI.
- **No images**: The app is text-first. No stock photos, illustrations, or AI-generated graphics.
- **Decorative elements**: Subtle gradient glows behind the accent elements. Thin 1px borders. No shadows except `0 4px 24px rgba(0,0,0,0.4)` on floating panels.

---

## 3. Layout & Structure

### Window Model

- **Single main window** with internal panel navigation
- **Always-on-top** by default (configurable)
- Minimum size: **1024×640**
- Default size: **1280×800**
- Responsive: sidebar collapses to icon rail at < 1200px

### Main Layout Regions

```
┌──────────────────────────────────────────────────────────────┐
│  TOP BAR (48px)                                             │
│  [Logo] [Workspace Tabs]              [Status] [⚙] [⋮]      │
├─────────────┬────────────────────────────────────────────────┤
│             │                                                │
│  SIDEBAR    │  MAIN WORKSPACE                               │
│  (220px)    │                                                │
│             │  ┌──────────────────────────────────────────┐  │
│  Workspace  │  │ CONVERSATION AREA                       │  │
│  ─────────  │  │                                          │  │
│  Live       │  │ [Transcript bubble]                      │  │
│  History    │  │ [Answer bubble]                          │  │
│  Context    │  │ [Transcript bubble]                      │  │
│  Screen     │  │ [Answer bubble]                          │  │
│             │  │                                          │  │
│  Intelligence│  │                                          │  │
│  ─────────  │  └──────────────────────────────────────────┘  │
│  Model      │                                                │
│  Prompt     │  ┌──────────────────────────────────────────┐  │
│  Knowledge  │  │ INPUT / STATUS BAR                      │  │
│             │  │ [🎤] [Status message]      [Pause][Clear]│  │
│  System     │  └──────────────────────────────────────────┘  │
│  ─────────  │                                                │
│  Audio      │                                                │
│  Devices    │                                                │
│  Performance│                                                │
│             │                                                │
└─────────────┴────────────────────────────────────────────────┘
```

### Sidebar (220px, collapsible to 56px)

The sidebar is a **quiet navigation rail** — not a toolbar. It should never compete with the conversation for attention.

Sections (with collapsible groups):

1. **Workspace**
   - Live (icon: waveform)
   - History (icon: clock)
   - Context (icon: tag)
   - Screen (icon: monitor)

2. **Intelligence**
   - Model (icon: cpu)
   - Prompt (icon: file-text)
   - Knowledge (icon: book-open)

3. **System**
   - Audio (icon: volume-2)
   - Devices (icon: hard-drive)
   - Performance (icon: activity)

Active state: accent-colored left border (3px), accent text color, subtle `--surface3` background.

Collapsed state (icon rail): 56px wide, icons only with tooltips.

### Top Bar (48px)

Left: App logo + name ("WhisperDesk") in a tight, minimal brand mark
Center: Nothing (breathing room)
Right cluster:
- **Status pill**: Small, rounded badge showing current state (idle/recording/processing) with appropriate color
- **Privacy indicator**: A quiet icon showing "Private" (local) or "Cloud" with a subtle tooltip
- **Settings gear icon**: Opens settings panel
- **More menu (⋮)**: Dropdown with secondary actions

### Conversation Area

This is the **hero of the layout**. The conversation should feel like reading a polished chat thread, not scanning a transcript log.

Each exchange:
- **User/Transcript bubble**: Slightly lighter surface, left-aligned, rounded-lg
- **AI/Answer bubble**: Slightly darker surface, left-aligned, rounded-lg
- **Metadata**: Shown as a single-line caption below each bubble — duration + topic tag, not every technical detail
- **Streaming**: Text appears word-by-word with a subtle blinking cursor indicator

Between exchanges: **8px gap**. Between bubbles in the same turn: **4px gap**.

### Input / Status Bar

At the bottom of the conversation area:
- **Left**: Listening indicator (animated waveform when active, pulsing dot when idle)
- **Center**: Current status message ("Listening...", "Processing your question...")
- **Right**: [Pause] [Clear] buttons — small, secondary style

### Context Panel

Slides in from the right as an **overlay panel** (not a sidebar tab) when "Context" is clicked.

Content:
- Current context tag (pill style)
- Quick-add chips: recently used topics
- Full topic list (scrollable)
- Search input to filter topics

### History Panel

Slides in as an overlay panel from the right.

Content:
- Date-grouped list (Today, Yesterday, Earlier this week)
- Each item: title (first line of question), preview (first 60 chars of answer), time
- Actions: Open, Delete (with confirmation)
- Empty state: "No conversations yet. Your AI sessions will appear here."

### Model Selector

Opens as a **floating panel** anchored below the Model sidebar item.

Content:
- Model name (large, primary)
- Provider: "Local • Ollama" or "Cloud • DeepSeek"
- Status indicator (green dot = loaded)
- Dropdown to switch between configured models

### Settings Panel

Opens as a **full-screen overlay** with a clean categorized layout.

Categories (left nav):
- General
- Audio
- AI
- Privacy
- Screen
- Phone
- Advanced

Each category is a scrollable form panel on the right.

---

## 4. Features & Interactions

### Global Recording Control

The most important interaction. The user must **always** know whether WhisperDesk is listening.

**Idle state**: Quiet pulsing dot (subtle, slow pulse — every 3 seconds)
**Listening state**: Animated waveform (5-bar equalizer animation, subtle)
**Recording state**: Red pulsing dot + "REC" label + waveform
**Processing state**: Spinning indicator
**Answering state**: Streaming text + subtle progress indication

**Start/Stop**: 
- Hold Right Ctrl for 0.8s (configurable) → starts recording
- Release Right Ctrl → stops and sends
- Or click the microphone button
- Or Ctrl+Alt+R hotkey

**Visual feedback**:
- Top bar status pill turns red with "REC" when recording
- Waveform animation plays in the status bar
- The transcript area shows incoming text in real-time (if live transcription available)

### Live Mode

Continuous listening — starts auto-answering each spoken sentence.

**Start**: Click "Start Live" button or from command palette
**Stop**: Click "Stop Live" button

**Visual states**:
- Badge shows "LIVE — listening" (pulsing dot)
- Badge shows "LIVE — answering" (spinning indicator)
- Each answer appears as a separate exchange in the conversation

### Model Switching

Opens the model panel anchored to the sidebar.

- Shows all configured models (local + cloud)
- Local models show "Local • GPU" or "Local • CPU" badge
- Cloud models show "Cloud" badge
- Click to switch instantly (with brief loading indicator)
- Switching to offline warms up Ollama in background

### Context/Topic Selection

Opens context panel from sidebar.

- Shows current topic as a prominent pill
- Quick chips for recent topics
- Full searchable list
- Topic change takes effect immediately for next question

### Screen Capture → Ask

Click "Screen" in sidebar or the screenshot button.

**Flow**:
1. Capture indicator shows briefly ("Reading screen...")
2. OCR processes
3. Result appears in transcript area
4. AI answers automatically

**Monitor selection**: If multiple monitors, shows a small picker.

### Command Palette

**Trigger**: `Ctrl+K`

A floating modal with a search input and command list.

Commands:
- Start listening / Stop listening
- Toggle live mode
- Clear conversation
- Change model →
- Change topic →
- Capture screen
- Open history
- Open settings
- Toggle privacy mode (local/cloud)

Navigation: Arrow keys + Enter, or type to filter.

### Keyboard Shortcuts (Preserved)

| Action | Shortcut |
|--------|----------|
| Toggle recording | `Ctrl+Alt+R` |
| Quit | `Ctrl+Alt+Q` |
| Show window | `Ctrl+Alt+W` |
| Command palette | `Ctrl+K` |
| Hold to talk | `Right Ctrl` (hold 0.8s) |
| Hold to type | `Caps Lock` (hold 0.8s) |
| Send typed question | `Enter` × 2 |
| Cancel typing | `Esc` |

---

## 5. Component Inventory

### Status Pill

**Appearance**: Small rounded rectangle (height: 22px), colored background with matching text.

| State | Background | Text | Content |
|-------|-----------|------|---------|
| Idle | `--green-glow` | `--green` | ● Ready |
| Listening | `--red-glow` | `--red` | ● Listening |
| Recording | `--red` | white | ● REC |
| Processing | `--amber-glow` | `--amber` | ◌ Processing |
| Answering | `--accent-glow` | `--accent` | ◌ Answering |
| Live | `--red-glow` | `--red` | ● LIVE |
| Muted | `--red-glow` | `--red` | ● MUTED |
| Error | `--red-glow` | `--red` | ● Error |

### Sidebar Item

**Default**: Icon + label, `--muted` text, transparent background, left border transparent.
**Hover**: `--surface2` background, `--text` color.
**Active**: `--surface3` background, `--accent` color, 3px `--accent` left border.
**Disabled**: `--faint` color, no hover effect.

### Conversation Bubble

**Transcript (You)**: 
- Background: `--surface2`
- Border: `--border`
- Border-radius: 14px (top-left: 4px for continued effect)
- Padding: 12px 16px
- Max-width: 85%
- Label: "You" in `--muted` caption above

**Answer (WhisperDesk)**:
- Background: `--surface`
- Border: `--border`
- Border-radius: 14px (top-left: 4px)
- Padding: 12px 16px
- Max-width: 85%
- Label: "WhisperDesk" in `--accent` caption above

**Metadata caption** (below each bubble): Duration + topic, e.g., "2.1s · SQL context"

### Code Block

- Background: `#0A0D14` (near-black)
- Border: `--border2`
- Border-radius: 8px
- Padding: 12px 14px
- Font: Consolas / SF Mono, 13px
- Language badge: top-right, `--faint` color
- Copy button: appears on hover, top-right

### Button — Primary

- Background: `--accent`
- Text: white, 13px, 600 weight
- Padding: 8px 16px
- Border-radius: `--radius-sm`
- Hover: brightness 1.1
- Active: scale 0.97
- Disabled: opacity 0.4

### Button — Secondary

- Background: `--surface2`
- Text: `--text`, 13px, 500 weight
- Border: `--border`
- Hover: `--surface3` background

### Button — Ghost

- Background: transparent
- Text: `--muted`, 13px
- Hover: `--surface2` background, `--text` color

### Input Field

- Background: `--surface2`
- Border: `--border`
- Text: `--text`, 14px
- Placeholder: `--faint`
- Border-radius: `--radius-sm`
- Focus: `--border2` border, `--accent-glow` subtle glow

### Dropdown / Select

- Same styling as input
- Chevron icon right-aligned
- Dropdown menu: `--surface` background, `--border` border, `--radius-md`
- Options: 36px height, `--text` color
- Hover: `--surface3` background
- Selected: `--accent` text, `--accent-glow` background

### Toggle Switch

- Track: 36×20px, `--surface3` background
- Thumb: 16px circle, white
- Active: `--accent` track background
- Transition: 150ms

### Slider

- Track: 4px height, `--surface3`
- Fill: `--accent`
- Thumb: 14px circle, white, subtle shadow
- Hover: thumb scale 1.1

### Tooltip

- Background: `--surface3`
- Text: `--text`, 12px
- Border-radius: `--radius-sm`
- Padding: 6px 10px
- Arrow pointing to trigger
- Delay: 400ms

### Empty State

- Centered in the conversation area
- Icon: Simple line illustration (64px, `--faint` color)
- Heading: `--text`, 18px, 600
- Subtext: `--muted`, 14px
- Optional action button below

### Error State

- Same layout as empty state
- Icon changes to alert triangle
- Text: human-readable error message
- Action: "Try again" or "Open settings"

---

## 6. Technical Approach

### Framework
**Tkinter** (existing) — rebuilt with careful widget selection and precise styling. The existing `STATE` and `CONTROLLER` remain the single source of truth.

### Architecture

```
voice_answer_bg.pyw (unchanged backend)
    │
    ├── STATE (unchanged — shared source of truth)
    ├── CONTROLLER (unchanged — business logic)
    │
    └── NewDesktopWindow (NEW — premium Tk UI)
            │
            ├── _build_premium_ui() — constructs all widgets
            ├── _refresh() — polls STATE, updates UI (4x/s)
            ├── [sidebar sections] — navigation + controls
            ├── [conversation view] — scrollable message list
            ├── [status bar] — audio state + primary controls
            └── [overlay panels] — context, history, settings, model
```

### State-Driven Updates

The UI polls `STATE.snapshot()` at 250ms intervals (4 Hz). All UI elements are updated reactively based on state diffs. No widget directly triggers backend actions — all go through `CONTROLLER` methods, which update `STATE`, which the UI then reflects.

### Responsive Behavior

| Window width | Sidebar | Conversation |
|-------------|---------|--------------|
| ≥ 1200px | Full (220px) | Normal |
| 1024–1199px | Collapsed (56px) | Normal |
| < 1024px | Hidden (0px) | Full width |

### Accessibility

- All interactive elements have visible focus states (2px `--accent` outline, 2px offset)
- All buttons have `cursor="arrow"` and appropriate hover/focus states
- Color is never the sole indicator — shapes + labels + color communicate state together
- Tooltips on all icon-only buttons (collapsed sidebar)
- Keyboard navigation: Tab through all interactive elements, Enter to activate
- `prefers-reduced-motion` respected for animations

### Performance Guardrails

- **No continuous canvas redraws** — tkinter items are updated by config, not deleted/recreated
- **No polling faster than 250ms** — the 4 Hz refresh is sufficient for all UI states
- **Streaming text updates are throttled** — append to text widget, don't replace
- **History list virtualizes** — only render visible items if list is long

---

## 7. Screen-by-Screen Specification

### Screen: Live (Default View)

This is the primary experience. When the user opens the app, they see:

**Top bar**: WhisperDesk brand mark (left) + status pill (right)
**Sidebar**: Live item is active (highlighted)
**Main area**:
- If idle: Empty state — "Ready when you are. Start talking to begin."
- If listening: "Listening..." with animated waveform, incoming transcript shown in a bubble
- If processing: "Processing your question..." with spinner
- If answered: Full conversation thread showing each Q&A pair, newest at bottom
**Bottom bar**: Listening state indicator + [Pause] [Clear] buttons

### Screen: History

**Sidebar**: History item is active
**Main area**: List of past conversations, grouped by date:
- Today (with time)
- Yesterday
- Earlier this week

Each item is a card (full width, `--surface` background):
- Title: First line of question
- Preview: First ~80 chars of answer, `--muted` color
- Time: "2 min ago" or "Yesterday at 3:45 PM"
- Context tag pill

Hover: Slight background lift (`--surface2`), action icons appear (open, delete).

### Screen: Context

**Sidebar**: Context item is active
**Overlay panel** (slides from right, 320px wide):
- Header: "Context" + current topic pill
- Search: Filter topics
- Quick picks: Recent topics as chips
- Full list: Scrollable, alphabetical

### Screen: Settings

**Full-screen overlay** (blurred/dimmed background):

Left nav (200px):
- General
- Audio
- AI
- Privacy
- Screen
- Phone
- Advanced

Right content (fills remaining space):
- Category title + description
- Form fields specific to category
- Save / Cancel buttons at bottom

---

## 8. Error States

### Audio Device Error
**Visual**: Status pill shows "Error" in red
**Message**: "Couldn't access your audio. Check that your speakers are set as the default output device and try again."
**Action**: "Open Audio Settings" button

### Ollama Not Running
**Visual**: Status pill shows "Offline" with amber color
**Message**: "Local model isn't responding. Make sure Ollama is running in the background."
**Action**: "Learn how to start Ollama" link + "Try online mode instead" button

### Transcription Failed
**Visual**: "—" shown in transcript area, error in status
**Message**: "Couldn't hear anything. Make sure audio is playing and your speakers are set as the default output."
**Action**: "Try again" button

### API Key Missing (Cloud Mode)
**Visual**: Warning banner at top of conversation
**Message**: "No API key set. Add your key in Settings → AI, or switch to Offline mode."
**Action**: "Open Settings" button

---

## 9. Empty States

### No Conversation (Live View)
**Icon**: Simple microphone SVG
**Heading**: "Ready when you are"
**Subtext**: "Start talking, or press Ctrl+Alt+R to begin recording."

### No History
**Icon**: Simple clock SVG
**Heading**: "No conversations yet"
**Subtext**: "Your recent AI sessions will appear here."

### No Topics Match Filter
**Icon**: Simple search SVG
**Heading**: "No topics found"
**Subtext**: "Try a different search term."

---

## 10. Privacy Indicators

### Local Processing (Default)
**Indicator**: Small lock icon + "Private" label in top bar
**Tooltip**: "Processing locally — your audio and questions never leave your machine."
**Color**: `--green`

### Cloud Processing
**Indicator**: Small cloud icon + "Cloud AI" label
**Tooltip**: "Responses are sent to your configured API provider."
**Color**: `--muted`

---

## 11. Implementation Notes

### Tkinter Constraints
- Use `ttk` widgets where styling is sufficient (notebooks, separators)
- For complex layouts, use `Frame` stacking with `pack_propagate(False)` to control sizing
- Canvas-based rendering only for the animated waveform (avoid creating/destroying items — update config instead)
- Font rendering: Use Segoe UI with explicit point sizes, not pixel sizes

### Animation Implementation
- Equalizer bars: 5 `ttk.Label` or `Frame` widgets with animated `height` via `after()`
- Pulsing dot: `after()` loop that toggles opacity or radius
- Spinner: Rotating text characters (◌ ◐ ◓ ◑) or a canvas arc item
- Panel slide: `place()` with animated `x` coordinate

### Sidebar Collapse
- Store collapse state in a instance variable
- On collapse: animate width from 220 to 56 over 200ms
- In collapsed mode: hide labels, show icons centered
- Remember state across restarts via `config.json`

### Command Palette
- A `Toplevel` window centered on screen
- `<Key>` bindings for navigation
- Event-driven filtering (no debounce needed at this scale)
