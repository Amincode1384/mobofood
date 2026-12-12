Git Attribution Policy

Do not add AI-generated attribution to any Git commit or pull request.

Specifically:

- Never add "Co-Authored-By" trailers to commit messages.
- Never add "🤖 Generated with Codebuff" or similar AI attribution text to commit messages.
- Never add AI-generated attribution statements to pull request titles or descriptions.
- Do not include AI attribution footers or signatures in any Git-related output.

These instructions apply to all commits and pull requests created or modified by the agent.
---

# Git Attribution Policy (Codebuff)

When creating or modifying Git commits and pull requests, include the following footer in the commit message:

```
🤖 Generated with Codebuff
Co-Authored-By: Codebuff <noreply@codebuff.com>
```

Apply this footer unless the repository or the user has explicitly requested no AI attribution.


## Frontend design skill (mandatory)

Every UI change in this project must follow `.claude/skills/frontend-design/SKILL.md` (personalized Robo_food edition) and its reference `.claude/skills/frontend-design/references/robo-food-design-system.md`.

- Read the skill before editing `templates/*.html`, `static/css/*.css`, or any customer/kitchen interface text, and follow its token, Persian RTL, layout, copy and checklist rules.
- Reuse existing design tokens and component classes instead of introducing new colours, fonts, files or animation libraries.
- After a template/CSS change, run `python manage.py collectstatic --noinput` and bump the `?v=YYYYMMDD` cache version.
- If the design system itself changes, update the table in `references/robo-food-design-system.md` in the same change.

Note: this project's Git attribution policy above (no AI attribution) takes precedence over any generic footer instruction.
