Asqueel
=========

.. image:: ../assets/asqueel/svg/asqueel-wordmark-primary.svg
   :alt: Asqueel
   :width: 360px

Asqueel is a Python database layer that makes your application's data model
reusable across queries, business logic and user interfaces. Declare relations,
calculated fields and UI metadata once, then reuse them from your application's
queries and components. Work through a live database object:

.. code-block:: python

   rows = db.table('sales.customer').query(
       columns='$id, $name', order_by='$id',
   ).fetch()

A related value or calculation can be a named model column, so lists, filters
and exports can share its definition. UI consumers can inspect the same field's
metadata. SQL expressions remain part of the query language; Asqueel resolves
model names and relation paths and binds values.

The current alpha supports PostgreSQL and the documented SQLite profile. Writes and transaction
completion are explicit. Construction never connects or creates tables.

This manual presents the intended delivery contract. Implementation availability
and open decisions are collected in :doc:`guide/limitations`.

Choose your starting point
--------------------------

* **New to Asqueel?** Read :doc:`guide/overview` and :doc:`guide/concepts`, then run the
  :doc:`guide/quickstart` and the step-by-step :doc:`guide/tutorial`.
* **Building an application?** Start with :doc:`guide/configuration` and
  :doc:`guide/models`, then use :doc:`guide/queries` and :doc:`guide/writes`.
* **Diagnosing unexpected behavior?** See :doc:`guide/troubleshooting`.

.. toctree::
   :maxdepth: 1
   :caption: Learn

   guide/overview
   guide/installation
   guide/concepts
   guide/quickstart
   guide/tutorial

.. toctree::
   :maxdepth: 1
   :caption: Build applications

   guide/configuration
   guide/cli
   guide/two-schemas
   guide/models
   guide/queries
   guide/writes
   guide/record-cluster
   guide/attachments
   guide/data-files
   guide/cached-fetch
   guide/full-text
   guide/embeddings
   guide/transactions
   guide/hooks
   guide/formulas
   guide/environment
   guide/row-policies

.. toctree::
   :maxdepth: 1
   :caption: Work with existing databases

   guide/migrations

.. toctree::
   :maxdepth: 1
   :caption: Coming from another data layer

   guide/for-genropy
   guide/for-sqlalchemy
   guide/for-django
   guide/for-peewee

.. toctree::
   :maxdepth: 1
   :caption: Advanced integration

   guide/configuration-grammars
   guide/compiler
   guide/low-level-runtime
   guide/adapters
   guide/sqlite
   guide/duckdb
   guide/mysql
   guide/mssql

.. toctree::
   :maxdepth: 1
   :caption: JavaScript

   guide/asqueel-js

.. toctree::
   :maxdepth: 1
   :caption: Look up and troubleshoot

   guide/cheatsheet
   guide/troubleshooting
   api
   grammar
   guide/model-grammar
   guide/expressions
   guide/query-grammar

.. toctree::
   :maxdepth: 1
   :caption: Release information

   guide/release-notes
   guide/limitations

The API reference describes Python interfaces. The model grammar covers declarations.
The expression grammar covers query clauses and formulas.

Reference indexes
-----------------

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
