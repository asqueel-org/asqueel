"""Two logical schemas using the migration adapter's attached-file layout."""
from genro_bag.resolvers import EnvResolver
from asqueel import SqlDatabaseConfig


class Recipe(SqlDatabaseConfig):
    def main(self, root):
        db = root.db()
        db.connection(name=EnvResolver('ASQUEEL_SQLITE_FILE', default='/tmp/asqueel-example.db'),
                      implementation='sqlite')
        schemas = db.packages()
        customer = schemas.package('contacts', sqlschema='contacts', sqlprefix=False).tables().table('customer', pkey='id')
        customer.column('id', dtype='I')
        customer.column('name', dtype='T')
        invoice = schemas.package('sales', sqlschema='sales', sqlprefix=False).tables().table('invoice', pkey='id')
        invoice.column('id', dtype='I')
        invoice.column('customer_id', dtype='I').relation('contacts.customer.id', foreign_key=False)
        invoice.column('description', dtype='T')
