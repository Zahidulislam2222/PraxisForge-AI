# PraxisForge AI design notes

This file explains how the visual system is used. It does not hold values. Every colour, font stack, spacing step, radius and motion timing is defined once, in the `:root` block at the top of [src/app/globals.css](src/app/globals.css). Read the values there; change them there.

## Direction

An editorial, paper-and-ink interface: warm off-white surfaces, near-black text, one copper accent, a quiet sage tone for supporting states, generous whitespace and a serif italic used for emphasis inside sans-serif headings. The private operations console uses the same system as the public site, tuned for dense real work rather than presentation. Motion is restrained and never required to understand the page.

## Where each kind of value lives

| Kind                                                              | Owner                                                 |
| ----------------------------------------------------------------- | ----------------------------------------------------- |
| Colour, type stacks, spacing scale, gutter, radius, motion timing | `:root` custom properties in `src/app/globals.css`    |
| Font files and their licences                                     | `public/fonts/`                                       |
| Routes, media sources, motion switches, SEO, external links       | `config/frontend.json`, validated in `src/lib/`       |
| Page copy and section structure                                   | `src/data/*.json`, validated by schemas in `src/lib/` |
| Reusable components                                               | `src/components/`                                     |

## Token roles

Use tokens by role, not by appearance.

- **Surfaces:** the paper tokens are page and panel backgrounds; the dark token is for inverted bands; the white token is for raised cards on paper.
- **Text:** the ink token is body and headings; the muted token is secondary text only where contrast has been checked.
- **Accent:** copper marks the primary action, links in running text and the focus ring. Its light variant is a tint for highlighted panels. Do not use copper for large fills.
- **Danger:** `--danger-tint` (background) with `--danger-ink` (text and rule) marks errors, failed outcomes and the critical service banner; never use it for decoration.
- **Supporting state:** the sage pair is for calm, positive or informational states.
- **Lines:** the line token is for hairline borders and dividers.
- **Spacing:** use the named scale steps and the fluid gutter; avoid one-off pixel gaps.
- **Type:** the sans stack for interface and body, the serif stack for emphasis inside headings, the mono stack for hashes, revisions and receipts.
- **Motion:** use the shared duration and easing tokens.

## Components and states

Buttons have a base class and ivory, dark and outline variants. Navigation, footer, editorial page sections (cards, steps, rows, FAQ, timeline, prose), the contact card, reveal-on-scroll wrapper, the public interactive walkthrough and the authenticated operations console with its knowledge and memory panels live in `src/components/`. Knowledge answers keep four distinct states: answered with citations, insufficient evidence, a stale citation (the cited version changed) and unavailable. Reuse these before adding a component.

Every interactive element needs visible hover, keyboard focus and disabled states. Focus uses the shared `:focus-visible` outline; never remove it. Every data view needs explicit loading, empty, error and unavailable states. Outcomes are always shown as distinct states: completed, failed, blocked, cancelled and uncertain must never share one style.

## Accessibility and motion rules

- Target WCAG 2.2 AA. Check contrast whenever a token changes or a new pairing is introduced.
- Honour `prefers-reduced-motion`: the stylesheet collapses animation and transition durations, and smooth scrolling is not started. The server-rendered tree must be identical for both preferences.
- Layout must hold from 320px to 1920px with no horizontal overflow. Long unbroken values such as revisions and hashes must wrap. Test with the longest real data loaded, not an empty state.
- Touch targets and keyboard order follow the visual order.

## Known debt

- The stylesheet is one large file. Split it by surface only as a planned, behaviour-preserving refactor.
- Many rules still use raw colour values instead of tokens, including the text selection colour. Replace them with tokens when a rule is next touched; do not add new raw values.
- Breakpoints are written as literals in media queries because CSS custom properties cannot be used there. Reuse the existing breakpoints instead of adding new ones.
- There is no dark colour scheme. Adding one is a design change that needs owner agreement first.

## Changing the design

New interface work reuses existing tokens and components first. A new token, a new component family or a change of visual direction is proposed with reasons and trade-offs and agreed with the owner before implementation, then recorded here. The project AI assistant's interface follows these same rules.
