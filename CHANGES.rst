..
    Copyright (C) 2026 CESNET z.s.p.o.

    Invenio-Testrig is free software; you can redistribute it and/or
    modify it under the terms of the MIT License; see LICENSE file for more
    details.

Changes
=======

Unreleased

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
