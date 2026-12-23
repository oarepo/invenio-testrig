..
    Copyright (C) 2026 CESNET z.s.p.o.

    Invenio-Testrig is free software; you can redistribute it and/or
    modify it under the terms of the MIT License; see LICENSE file for more
    details.

Changes
=======

Unreleased

- ``repo e2e`` follows the current invenio-e2e setup (its README steps): keeps the repository's own
  ``e2e/`` (copies the template only if there is none), generates the test users, communities and
  records (``invenio-e2e-prepare-fixtures``), sets up the services without demo data (or with
  ``e2e_setup`` from ``e2e/env.sh``), runs ``invenio-e2e-run-server`` (Granian, Celery, Mailpit) and
  waits until it answers instead of a fixed minute. ``--thorough-ui`` (workflow input ``e2e-ui``)
  runs the whole suite, the UI tests included; otherwise the REST API tests (``--project API``).
  ``--max-failures`` is gone, so a run reports every failing test. The ``default`` S3 bucket gets
  CORS (any origin; GET, PUT, POST, HEAD; ``ETag`` exposed) for the browser's direct multipart uploads.
  Accessibility violations fail the UI tests (``E2E_A11Y_FAIL=1`` for invenio-e2e); the new
  ``e2e-a11y-warnings`` workflow input (``repo e2e --a11y-warnings``) reports them as warnings.
- Report: a repository run (tests, e2e, audit) that crashes, e.g. because the server does not start or
  the installation fails, is reported as failed instead of "Not tested"; the error is in its log.
  Failed repository tests, e2e tests and audit now also set the overall status to "Complete with Errors".
- Report: new "E2E Tests" section with the test counts and the failed and flaky tests, linked to their
  details in the Playwright report, videos and screenshots (also ``e2e_tests`` in ``data.json``). The
  results are read from the Playwright HTML report, no change of the Playwright configuration is needed.
- Report: all values are HTML-escaped (quotes in a vulnerability description broke its tooltip), and
  the header background no longer covers the whole page (unclosed ``<div>``).
- ``repo e2e`` saves the output of Playwright to the e2e log; the link to it in the report was broken.
- ``repo e2e`` runs the server in its own process group. Stopping it (``kill 0`` in
  ``invenio-e2e-run-server``) no longer kills the testrig and the GitHub runner, which cancelled the
  job before the results were uploaded and left the e2e result "Pending" in the report.
- Workflow: the OS packages are installed from the GitHub Actions cache (``eclipse-score/apt-install``,
  pinned to a commit), so stalled Ubuntu mirrors no longer delay every job. The ``prepare`` job, which
  fills the cache, gives up after 15 minutes.
- Workflow: ``setuptools`` is installed together with ``invenio-cli``, which needs its ``distutils`` but
  does not declare it. All jobs failed since pipenv 2026.14.5, which no longer depends on setuptools.
- ``github``: new ``--e2e-a11y-warnings``, passed as the ``e2e-a11y-warnings`` input. Workflow template 1.9.0
  adds the input.
- New ``repo audit`` command and ``audit_repository`` workflow job: the seed repository is installed
  with the patches applied and its packages are checked with ``pip-audit``; the job fails on any known
  vulnerability. The result (with the list of vulnerabilities) is shown in the report and ``data.json``.
  Opt out with the ``skip-audit`` workflow input, ``github --no-audit`` or ``setup --no-audit``.
- Workflow template 1.7.0 adds the ``skip-audit`` input.
- New ``pytest-opts`` input (``github --pytest-opts``, ``test --pytest-opts``): extra pytest options
  per tested package as ``package:options`` items, e.g. ``pkg:-x other:"-k 'not slow' -v"``. They are
  appended to ``PYTEST_ADDOPTS``. Workflow template 1.8.0 adds the input.
- ``github``: new ``--non-interactive`` mode for automation. It identifies the dispatched run by
  its name (the ``--name`` value), prints ``run-id:``/``run-url:`` lines, never opens a browser,
  and fails when the workflow file can't be updated.
- Workflow template 1.6.0 sets ``run-name`` from the ``name`` input, so runs are titled by their test
  name. Repositories on an older, unmodified template are updated automatically.
- ``github``: a failed workflow dispatch now exits with an error instead of only printing a warning.
- ``github``: new ``--no-create-repository``: a missing or inaccessible target repository is an error
  instead of being created (for automation with a token limited to one existing repository).

Version 1.0.0.dev0

- Initial public release.
