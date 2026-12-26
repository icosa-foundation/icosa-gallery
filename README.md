# Icosa Gallery

![Icosa Gallery](docs/images/icosa-gallery-screenshot.jpg)

Icosa Gallery is an open source 3D model hosting solution, intended as a replacement for the defunct [Google Poly](https://en.wikipedia.org/wiki/Poly_(website)).

It's designed to be easy to self-host and customize. We hope organizations and individuals will run their own instances to host and share 3D models.

Our official instance is available at [https://icosa.gallery](https://icosa.gallery) and we have attempted to restore as much public content from Poly as possible. We'd like to thank [Archive Team](https://wiki.archiveteam.org/) volunteers for their timely preservation work and the [Internet Archive](https://archive.org) for hosting the historically valuable work.

We aim to develop integration into a wide range of apps and platforms and current integrations including [Open Brush](https://openbrush.app), [Open Blocks](https://openblocks.app), [Blender](https://blender.org) and [Godot](https://godotengine.org). See the section below on "Clients, plugins and integrations" for more info.

## Philosophy and Tech Stack

The backend code is built on Django - a clean, mature and stable web framework with a strong ecosystem.

We aim to avoid heavy javascript frameworks on the front end as we are firm believers in [progressive enhancement](https://en.wikipedia.org/wiki/Progressive_enhancement). We mainly use vanilla JS with a light scattering of HTMX where it is useful.

Docker Compose is used for deployment and local development. If a Docker-less local development setup is required, you can use virtualenvs and SQLite. See below for more info on both methods.

We currently support PostgreSQL as the database backend but this is not a hard dependency and it should be simple to swap out your relational database of choice (from local tests, SQLite seems perfectly viable).

* [Docker Compose](https://docs.docker.com/compose/)
* [Django](https://www.djangoproject.com/)
* [PostgreSQL](https://www.postgresql.org/)
* [Django Ninja](https://django-ninja.rest-framework.com/)
* [HTMX](https://htmx.org/)
* [three.js](https://threejs.org/)

## Getting Started

> [!NOTE]
> This codebase is not currently at a stable release and we may still perform some significant refactoring. If you plan to fork Icosa Gallery to customize it for your own needs then we recommend you get in touch so we can keep you informed of anything you might need to know ahead of time. 

For local development, run `./run-local.sh` to start the app with SQLite and no Docker. See [the installation guide](docs/INSTALL.md) for details and deployment
instructions.

### Localizing public app lists

Preview the external files needed for the first two screens of each public list in Open Brush and Open Blocks.

```sh
docker compose exec django python manage.py localize_external_formats --app-defaults both --screens 2 --dry-run
```

Use `open-brush` or `open-blocks` in place of `both` to target one app. Remove `--dry-run` to queue Huey tasks, or replace it with `--foreground --limit 1` to migrate one format immediately.

Each run queries the current gallery database using the public API filters and `license=REMIXABLE`. The command covers both mobile and desktop defaults. Liked and personal lists are excluded.

| List | Formats | Triangle limits | Ordering | Items per screen |
| --- | --- | --- | --- | --- |
| Open Brush models | GLTF2, OBJ or VOX, excluding TILT assets | 1–80,000 | Featured uses curated BEST, All uses DISPLAY_NAME | 6 |
| Open Brush featured sketches | TILT | Up to 600,000 mobile or 2,147,483,647 desktop | Curated BEST | 6 then 9 |
| Open Blocks models | BLOCKS | 1–5,000 mobile or 1–9,000 desktop | Featured uses curated BEST, All uses NEWEST | 9 |

`--screens` defaults to one per list. Selection stops at 99 results per Open Brush list and 90 per Open Blocks list. The command takes each screen before skipping local files, so repeating a run keeps the same scope as long as the lists are unchanged. It targets Open Brush's selected model or sketch download and Open Blocks' native editable file. It skips formats where only the ZIP is external. `--limit` caps the total after deduplicating formats across lists.

### Undoing localization

Each nonempty localization run prints a batch ID. Keep the JSON history in `django/localization_history/` private and backed up. If you set `DJANGO_LOCALIZATION_HISTORY_DIR`, use the same persistent directory for Django and Huey. Dry runs create no history.

Preview an undo, then remove `--dry-run` to apply it.

```sh
docker compose exec django python manage.py undo_external_localization --batch-id BATCH_ID --dry-run
```

Undo closes the batch to queued jobs and retries, restores unchanged records, reports conflicts, and leaves stored files intact. Both commands refresh affected CORS permissions automatically.

### Refreshing CORS and response caches

To refresh cached URLs after localization or undo, run `./clear-response-caches.sh` on the Compose host **after the batch finishes**. This step is optional. Featured lists can otherwise remain cached for up to two days.

The script clears **gallery-wide** resource and format CORS permissions in Redis, then Django response caches, then Varnish responses. This removes stale permission checks that in-flight requests may have cached during the batch. Expect extra work as requests repopulate the caches. The script skips stopped or absent services and leaves sessions and the configured CORS allow list intact.

## API

![api.png](docs/images/api.jpg)

The official instance of the Icosa Gallery has OpenAPI docs here: [https://api.icosa.gallery/v1/docs](https://api.icosa.gallery/v1/docs).

If you deploy your own instance the docs will be at `api.yoursite.com/v1/docs/` or `yoursite.com/api/v1/docs/` depending on your configuration.

## Clients, plugins and integrations

### Open Brush

![openbrush.jpg](docs/images/openbrush.jpg)

Browsing and publishing is built in directly to [Open Brush](https://openbrush.app)

### Open Blocks

![openblocks.jpg](docs/images/openblocks.jpg)

Browsing and publishing is built in directly to [Open Blocks](https://openblocks.app)

### Web

![gallery-viewer.png](docs/images/gallery-viewer.jpg)

* Three.js based viewer: [Gallery Viewer](https://github.com/icosa-foundation/gallery-viewer)
* Open Brush Material Importer (used by gallery-viewer): [three-icosa](https://github.com/icosa-foundation/three-icosa)

We would like to add support for [Babylon.js](https://www.babylonjs.com/) and [PlayCanvas](https://playcanvas.com/) based viewers in the future. If you are interested in helping with this please get in touch.

### Unity 

![unity-client.png](docs/images/icosa-toolkit.jpg)

Asset browser and importer for editor and runtime: [Icosa Toolkit Unity](https://github.com/icosa-foundation/icosa-toolkit-unity)

### Blender

![blender.png](docs/images/blender.jpg)

Plugin for browsing and importing assets from Icosa Gallery: [Icosa Gallery Blender Plugin](https://github.com/icosa-foundation/icosa-blender-plugin)

### Godot

![godot.png](docs/images/godot.jpg)

Asset browser and importer for editor and runtime: [Godot Addon](https://github.com/icosa-foundation/icosa-godot-addon)

### Hubs

![hubs.png](docs/images/hubs.jpg)

We have pull requests to integrate Icosa Gallery as an asset source in [Hubs](https://hubsfoundation.org/):

https://github.com/Hubs-Foundation/Spoke/pull/1301
https://github.com/Hubs-Foundation/reticulum/pull/723

## Funding

This project is funded through [NGI0 Entrust](https://nlnet.nl/entrust), a fund established by [NLnet](https://nlnet.nl) with financial support from the European Commission's [Next Generation Internet](https://ngi.eu) program. Learn more at the [NLnet project page](https://nlnet.nl/project/IcosaGallery).

[<img src="https://nlnet.nl/logo/banner.png" alt="NLnet foundation logo" width="20%" />](https://nlnet.nl)
[<img src="https://nlnet.nl/image/logos/NGI0_tag.svg" alt="NGI Zero Logo" width="20%" />](https://nlnet.nl/entrust)
