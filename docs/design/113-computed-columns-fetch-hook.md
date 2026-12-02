# 113 — computedColumn e hook della fetch

29 ottobre 2026. Decisioni concordate per reintrodurre le colonne calcolate
dal codice applicativo e affiancarle a un hook sui risultati della fetch.
Questo documento definisce il contratto da implementare: gli esempi della
nuova API non attestano funzionalità già disponibili. La numerazione 1–13
conserva i riferimenti usati nella discussione.

## 1. Nome e significato

Il nome pubblico è `computedColumn`. Dichiara una colonna virtuale il cui
valore viene calcolato da un metodo applicativo dopo la lettura SQL.
`formulaColumn` continua a indicare una formula valutata dal database.
Il nome è indipendente dal linguaggio del runtime.

```python
def config_db(self, pkg):
    tbl = pkg.table('invoice', pkey='id')
    tbl.column('id', dtype='L')
    tbl.column('total', dtype='N')
    tbl.column('currency', dtype='T')
    tbl.computedColumn(
        'formatted_total',
        dtype='T',
        method='format_total',
        depends_on='$total,$currency',
    )

def format_total(self, row, field):
    return f"{row['total']:.2f} {row['currency']}"
```

## 2. Dipendenze aggiunte dal compilatore

`depends_on` dichiara i campi necessari al metodo. Il compilatore aggiunge
alla selezione le dipendenze mancanti, senza duplicare quelle già disponibili
con il nome atteso. Le dipendenze possono comprendere campi fisici, formule
SQL e altre computed.

La sola identità del campo sorgente non basta: `$abc AS x` non soddisfa la
dipendenza `$abc`, perché nella riga quel valore è disponibile come `x`.
In questo caso il compilatore seleziona il campo due volte, schematicamente:

```sql
SELECT abc AS x, abc AS abc, ...
```

Il metodo può leggere `row['abc']`; `x` conserva il nome chiesto dalla query.
Non si introduce una vista della riga che rimappa automaticamente gli alias
verso i nomi originali.

## 3. Dipendenze interne e risultato pubblico

I campi aggiunti automaticamente sono disponibili durante il calcolo, ma
vengono rimossi prima di consegnare il risultato. I campi richiesti
esplicitamente rimangono, con i nomi richiesti.

Il compilatore deve distinguere le proiezioni pubbliche da quelle aggiunte
per soddisfare le dipendenze. La pulizia rimuove soltanto queste ultime,
dopo che tutte le computed che le usano sono state calcolate.

## 4. Alias e riga passata al metodo

Il metodo lavora sulla riga letta, con i nomi effettivi della selezione e le
eventuali dipendenze interne. L'alias della computed determina dove scrivere
il valore restituito dal metodo.

```python
tbl.computedColumn('foo', depends_on='$abc')

def computedColumn_foo(self, row, field):
    return row['abc'] * 2
```

Per la richiesta `$abc AS x,$foo AS y`, con `abc = 7`:

| Momento | Contenuto significativo della riga |
| --- | --- |
| Prima del calcolo | `x = 7`, `abc = 7` interno |
| Chiamata | `computedColumn_foo(row, field='foo')` |
| Dopo il calcolo | `x = 7`, `abc = 7` interno, `y = 14` |
| Risultato pubblico | `x = 7`, `y = 14` |

La rappresentazione dell'eventuale posto riservato a `y` prima del calcolo
è un dettaglio implementativo, non un requisito di questo esempio.

## 5. Dipendenze tra computed

Se B dipende da A, il compilatore include anche A e dispone il calcolo
nell'ordine A → B. Le computed aggiunte solo come dipendenze sono interne
e seguono le stesse regole di visibilità delle altre dipendenze.
Una dipendenza circolare produce un errore esplicito.

## 6. Uniformità delle letture

Le computed vengono calcolate in tutti i percorsi che restituiscono dati
applicativi: `fetch()`, `fetchRecord()`, lettura a blocchi ed esportazioni.
Questi percorsi condividono le regole di esecuzione e pulizia delle dipendenze.
Il caso della cache è precisato al punto 11.

## 7. Riconoscimento e limiti SQL

Il compilatore riconosce una `computedColumn` nel modello, così può
distinguere un uso non consentito da una colonna inesistente.

In selezione prepara le dipendenze e il calcolo successivo. Dove serve
un'espressione SQL, rifiuta la computed con un errore che identifica colonna
e contesto, per esempio: «La colonna score è computed e non può essere usata
in WHERE».

Sono rifiutati gli usi della computed in `WHERE`, `ORDER BY`, `GROUP BY`,
`HAVING`, aggregazioni ed espressioni o formule SQL che ne richiedano il valore.
Non si sostituisce silenziosamente il riferimento con `NULL` e non si spostano
automaticamente filtri o ordinamenti dopo il fetch.

```python
query('$id,$score')                       # ammesso
query('$id', where='$score > 10')         # errore
query('$id,$score', order_by='$score')     # errore
query('SUM($score) AS total')             # errore
```

## 8. DISTINCT e GROUP BY

Con `DISTINCT` o `GROUP BY`, una computed è ammessa soltanto se tutte le sue
dipendenze sono già disponibili nel risultato SQL. Il compilatore non aggiunge
dipendenze e non modifica il raggruppamento o il DISTINCT per renderla eseguibile;
se mancano dati, segnala le dipendenze mancanti.

Vale anche il requisito del nome atteso dal metodo: una dipendenza presente
soltanto sotto un altro alias non autorizza l'aggiunta di una proiezione interna.
Per dipendenze tra computed, la verifica riguarda i dati SQL necessari lungo
l'intera catena.

Il `DISTINCT` opera sui valori SQL prima del calcolo; non garantisce l'unicità
dei valori computed. Non si applica una seconda deduplicazione implicita dopo
il calcolo. La regola non autorizza una computed come chiave di `GROUP BY`.

## 9. Metodo e sessione corrente

Il metodo viene eseguito sulla tabella della sessione corrente, con il corretto
`self.db` e il relativo ambiente. Se il metodo da eseguire non esiste, viene
sollevato un errore esplicito: non si restituisce silenziosamente `NULL`.

## 10. Convenzione dei metodi e runtime

`method` è facoltativo:

- Se presente, identifica il metodo da chiamare.
- Se assente, `computedColumn('foo')` cerca `computedColumn_foo`.

Il metodo riceve la riga e il parametro nominato `field`, che contiene il nome
della computed dichiarata, non l'alias della query. Restituisce il singolo
valore da assegnare. La chiamata è `handler(row, field='foo')`, anche quando
si usa il metodo convenzionale.

Un metodo esplicito può servire più computed:

```python
tbl.computedColumn('foo', method='compute_value', depends_on='$abc')
tbl.computedColumn('bar', method='compute_value', depends_on='$abc')

def compute_value(self, row, field):
    if field == 'foo':
        return row['abc'] * 2
    return row['abc'] * 3
```

Con `$foo AS x`, il metodo riceve `field='foo'` e il runtime scrive il valore
in `x`.

Nome, tipo, dipendenze e riferimento al metodo appartengono alla dichiarazione
portabile. Il modello JSON non contiene codice eseguibile. Python e JavaScript
forniscono ciascuno l'implementazione nel proprio runtime, con la medesima
convenzione dei nomi. Non è prevista una traduzione automatica del codice.
Un client JavaScript che riceve righe già calcolate dal server Python non
ricalcola le computed.

## 11. Cached fetch

La cache conserva i dati SQL e le dipendenze necessarie. Le computed vengono
calcolate quando si leggono le righe dalla cache, nella sessione corrente;
le dipendenze interne vengono poi rimosse come nel fetch ordinario.

I dati SQL sono quindi congelati alla materializzazione, mentre i valori
computed riflettono l'ambiente e il metodo al momento della lettura.
Non si salva come valore definitivo della computed un segnaposto SQL `NULL`.
Filtri e ordinamenti eseguiti nel database sulla cache restano soggetti al
limite del punto 7.

L'attuale [cached fetch](../guide/cached-fetch.md) materializza direttamente
nel database. Per realizzare questa decisione occorre conservare anche le
informazioni necessarie a ricostruire proiezioni pubbliche, dipendenze e calcoli
alla successiva lettura; il loro formato non è ancora deciso.

## 12. Elaborazioni batch tramite hook della fetch

Le computed calcolano un valore per riga. Non si introduce `batch=True` né
una seconda firma dei loro metodi per lavorare su blocchi.

Le elaborazioni collettive sono affidate a un hook sulla fetch, che riceve
le righe e può elaborarle insieme senza richiedere computed nel modello.
Computed e hook possono essere usati separatamente oppure insieme.

Quando sono presenti entrambi, l'ordine concordato è:

```text
lettura SQL o lettura dei dati SQL dalla cache
→ calcolo delle computed nell'ordine delle dipendenze
→ rimozione delle dipendenze interne
→ hook sulle righe con i nomi richiesti dalla query
→ restituzione
```

L'hook vede il risultato pubblico, comprese le computed valorizzate. Non vede
le dipendenze interne già rimosse; i dati che gli occorrono devono essere
disponibili nella selezione pubblica. Il suo scopo è consentire elaborazioni
sull'insieme, comprese operazioni batch, senza complicare il contratto delle
computed.

Il nome pubblico dell'hook, la sua registrazione, la firma e il contratto del
valore restituito non sono ancora fissati. In particolare non è stato deciso
se modifichi le righe in loco, restituisca una nuova raccolta o ammetta entrambe
le forme. Non si assume la semantica legacy di eliminazione o moltiplicazione
delle righe.

## 13. Migrazione dal legacy

L'API prevista per Asqueel espone soltanto `computedColumn`. Non si introduce
un alias `pyColumn` né una traduzione automatica degli attributi o delle
convenzioni legacy nel core.

La migrazione va documentata; un eventuale adapter Genropy potrà tradurre:

| Legacy | Nuovo contratto |
| --- | --- |
| `pyColumn` | `computedColumn` |
| `required_columns` | `depends_on`, gestito dal compilatore |
| `py_method` o `method` | `method` |
| `pyColumn_foo` implicito | metodo esplicito adattato oppure `computedColumn_foo` |

La tabella descrive il lavoro di migrazione, non alias accettati dall'API.
L'eventuale rimozione della dichiarazione `pyColumn` oggi presente nella
grammatica dovrà essere accompagnata dalle note di migrazione.

## Meccanismi legacy esaminati

`cachedRecord` conserva singoli record per chiave e può evitare letture ripetute
all'interno di un metodo per riga. Memorizza anche le `pyColumn` già valutate:
un accesso soddisfatto dalla cache non le ricalcola. Richiedere nuove virtuali
ricarica il record con l'unione delle virtuali richieste e già presenti.
Questo comportamento è distinto dal cached fetch deciso al punto 11.
Non è stata decisa la reintroduzione di `cachedRecord` in Asqueel.

Il legacy `applymethod` viene eseguito dal livello applicativo sulla selezione
già caricata, dopo le `pyColumn` e prima dell'eventuale congelamento.
`selection.apply(callback)` è un meccanismo distinto: applica un callback per
riga e può aggiornarla, eliminarla o sostituirla con più righe. Questi precedenti
motivano l'hook, ma non ne definiscono automaticamente l'API.

Riferimenti nei sorgenti Genropy esaminati, relativi alla radice del repository:

- `gnrpy/gnr/sql/gnrsqltable/record.py`: `cachedRecord`, `tableCachedData`.
- `gnrpy/gnr/sql/gnrsqldata/query.py`: `fetch`, `handlePyColumns`, `selection`.
- `gnrpy/gnr/web/gnrwebpage_proxy/apphandler/get_selection.py`: `applymethod`.
- `gnrpy/gnr/sql/gnrsqldata/selection.py`: `apply`.

## Dettagli ancora da definire

Questi punti non modificano le decisioni sopra, ma richiedono un contratto prima
dell'implementazione:

- Nome, registrazione e firma dell'hook, parametri aggiuntivi e valore restituito.
- Invocazione dell'hook su `fetchRecord`, esportazioni e letture a blocchi:
  raccolta completa o singolo blocco, senza materializzare implicitamente tutto.
- Collisioni fra alias pubblici e nomi necessari alle dipendenze; selezioni
  multiple della stessa computed sotto alias diversi e numero di valutazioni.
- Sintassi e nomi delle dipendenze relazionali, inclusi i percorsi verso altre
  tabelle; inclusione delle computed nelle selezioni wildcard.
- Metadati e loro durata nel cached fetch, per riaprire la cache e ritrovare
  dichiarazioni, metodi, alias e dipendenze.
- Comportamento dei cursori SQL diretti e dei terminali che non restituiscono
  righe applicative, oltre ai percorsi concordati al punto 6.

## Verifiche richieste all'implementazione

La futura verifica del contratto dovrà coprire almeno:

1. Dipendenze già presenti, aggiunte internamente o presenti sotto altro alias;
   rimozione dei soli campi interni e conservazione di nomi e valori pubblici.
2. Alias della computed distinti da `field`, metodo convenzionale e metodo
   condiviso fra più computed; errore per metodo mancante.
3. Catene di dipendenze e rifiuto dei cicli.
4. Rifiuti SQL con diagnosi specifica; `DISTINCT` e `GROUP BY` senza aggiunte
   implicite di dipendenze o modifiche dei gruppi.
5. Uniformità di fetch, record, blocchi ed esportazioni e uso della sessione
   corrente durante il calcolo.
6. Cache con dati SQL congelati e computed ricalcolate alla lettura, senza
   esposizione delle dipendenze interne.
7. Hook senza computed e insieme alle computed, dopo la pulizia, secondo la
   firma e le modalità di invocazione che saranno definite.

Questa lista è un criterio di accettazione futuro, non un resoconto di test
già eseguiti sulla nuova API.
