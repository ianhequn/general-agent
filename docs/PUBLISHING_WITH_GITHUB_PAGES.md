# Publish the MyCodex product site

This guide documents the real deployment path for this repository. The public project site is hosted by GitHub Pages at:

<https://ianhequn.github.io/general-agent/>

No domain purchase or separate hosting account is required for this URL. A custom domain is optional and is not configured.

## What is being published

Only the static files in `site/` are uploaded. The Python service, desktop application, repository secrets, and other files are not part of the Pages artifact. GitHub Pages makes the uploaded site public, so check the `site/` directory for private information before publishing.

## First deployment result

- Deployment run: [47121563029](https://github.com/ianhequn/general-agent/actions/runs/47121563029) — `deploy` succeeded.
- Public homepage and both local assets (`style.css`, `site.js`) returned HTTP 200.
- Playwright opened the public URL, found the expected MyCodex title, and reported zero browser console errors.
- At 390 px and 1440 px viewport widths, the deployed page's document width matched the viewport; no horizontal overflow was present.

## One-time setup

1. Create a GitHub account and a public repository. A public repository can use GitHub Pages on GitHub Free.
2. Add the website files under `site/` and commit them to `main`.
3. In repository **Settings → Pages**, set **Build and deployment → Source** to **GitHub Actions**.
4. Add `.github/workflows/deploy-pages.yml` with the deployment workflow in this repository.
5. Push to `main`. In **Actions → Deploy product site**, wait for the `deploy` job to finish. The workflow environment reports the published URL.
6. Open the URL and verify the page, stylesheet, JavaScript, mobile layout, and browser console.

The repository owner can also configure the Pages source through the GitHub Pages API. This repository was initialized with `build_type: workflow`; verify the live setting using `gh api repos/ianhequn/general-agent/pages`.

## Normal update cycle

1. Edit `site/index.html`, `site/style.css`, or `site/site.js`.
2. Preview locally with `python -m http.server 4173 --directory site`, then open `http://localhost:4173`.
3. Run `npm ci` once when setting up the checkout, then run `npm run test:site` to check the local site at desktop and mobile widths.
4. Commit and push the site change to `main`.
5. GitHub Actions uploads only `site/` and deploys it. Check the workflow run, then inspect the public URL.

Pull requests run the repository's site acceptance checks but do not publish. Only pushes to `main` and manual `workflow_dispatch` deploy to the public site.

## How the workflow works

`deploy-pages.yml` checks out the repository, uploads `site/` as a Pages artifact, and publishes that artifact. Its permissions are limited to repository read access, Pages write access, and the OIDC identity token required by the official deploy action. Actions are pinned to commit SHAs.

The repository uses a **project site**, so the URL includes `/general-agent/`. Page assets use relative paths (`style.css` and `site.js`), which work both in the local preview and under this URL prefix.

## Custom domain (optional)

To use a personal domain, first register one with a domain registrar; this is usually a paid, recurring service. Then add the domain in **Settings → Pages → Custom domain**, configure the DNS records GitHub shows for the chosen domain type, wait for DNS verification and certificate provisioning, and enable HTTPS. Do not add a `CNAME` file or change DNS until you own the domain. The current site stays on the free GitHub Pages URL.

## Troubleshooting

- **404 after a successful push:** confirm the Pages source is GitHub Actions, check the `Deploy product site` run, and wait a few minutes for the first publication.
- **CSS or JavaScript missing:** keep site asset references relative. Do not use `/style.css`, because the project site lives below `/general-agent/`.
- **Deployment permission error:** verify Pages is enabled for the repository and that the workflow has `pages: write` and `id-token: write`.
- **A change does not deploy:** the automatic workflow watches `site/**` and its own workflow file. Other repository changes do not redeploy the site.
- **Undo a bad publish:** revert the site commit and push to `main`; the same workflow republishes the reverted files.

## References

- [GitHub Docs: configuring a publishing source](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)
- [GitHub Docs: deploy a website automatically](https://docs.github.com/en/get-started/start-your-journey/deploying-your-website-automatically)
- [GitHub REST API: Pages](https://docs.github.com/en/rest/pages/pages)
