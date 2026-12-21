#!/usr/bin/env python3
"""
update_db.py — Golden Stack CSV → Supabase
Procesa el output crudo (16 columnas TSV) e inserta en:
  metricas, marcas, dominios, respuestas

Uso:
    python update_db.py archivo1.csv [archivo2.csv ...]
    python update_db.py --folder /ruta/a/carpeta/

Requiere: DATABASE_URL como variable de entorno (connection string de Supabase, puerto 6543)

Backend HTTPS (sin Postgres directo, p. ej. desde el box):
    GS_DB_BACKEND=rest SUPABASE_SERVICE_KEY=... [SUPABASE_URL=https://<ref>.supabase.co] \
        python update_db.py [--dry-run] archivo.csv
  Usa PostgREST con on_conflict + Prefer: resolution=merge-duplicates (misma
  semántica ON CONFLICT DO UPDATE que upsert_table). --dry-run arma los payloads
  sin escribir.
"""

import os, sys, re, json, glob
from collections import Counter
import pandas as pd
from datetime import datetime, date
from urllib.parse import urlparse
try:  # backend Postgres directo (opcional si GS_DB_BACKEND=rest)
    import psycopg2
    from psycopg2.extras import execute_values
except ImportError:  # pragma: no cover - entorno solo REST
    psycopg2 = None
    execute_values = None

import gs_leadership
from gs_automation.aio_citations import (
    UNRESOLVED_GOTO, EXCLUDED_GOOGLE, DIRECT_URL_GOOGLE,
)
from gs_automation.goto_resolution import (
    QUALITY_MIN_PCT, is_own_brand_no_host, pending_gotos, quality_by_batch,
)


# ── Dominios del ecosistema Alegra ───────────────────────────────────────────
ECOSYSTEM_DOMAINS = {
    'alegra.com':                'Alegra',
    'blog.alegra.com':           'Alegra',
    'ayuda.alegra.com':          'Alegra',
    'novedades.alegra.com':      'Alegra',
    # Dominio propio de Alegra Colombia: sus URLs replican las rutas de alegra.com
    # (Joan, t377u, 22/11/2026). Antes se contaba como externo (CAT-004).
    'alegra.co':                 'Alegra',
    # alegra.com.pe sirve las páginas de México (p. ej. /mexico/precios/) con canonical a
    # www.alegra.com/mexico/precios/ (Joan, t381u, 22/11/2026).
    'alegra.com.pe':             'Alegra',
    'siemprealdia.co':           'Alegra',
    'programascontabilidad.com': 'Alegra',
    # goto de Google cuyo unico dato es la fuente "Alegra" (host no recuperable).
    # v2.7: nunca llega a domain_counts (solo numerador de la citación, ver
    # is_own_brand_no_host en process_group); se deja por compatibilidad.
    'ecosistema-alegra-sin-host': 'Alegra',
}

# ── Marcas a rastrear (regex case-insensitive) ────────────────────────────────
BRAND_PATTERNS = {
    # ── Tier 0: marcas core originales ───────────────────────────────
    'Alegra':      r'\balegra\b',
    'CONTPAQi':    r'\bcontpaqi\b',
    'Aspel':       r'\baspel\b',
    'Microsip':    r'\bmicrosip\b',
    'Bind ERP':    r'\bbind[\s\-]?erp\b',
    'QuickBooks':  r'\bquickbooks\b',
    'Miskuentas':  r'\bmiskuentas\b',
    'Xero':        r'\bxero\b',
    'Holded':      r'\bholded\b',
    'Contalink':   r'\bcontalink\b',
    'Siigo':       r'\bsiigo\b',
    # ── Tier 1: marcas detectadas en respuestas reales CO/DO/CR ──────
    'MiComercio':      r'\bmicomercio\b',
    'Aliaddo':         r'\baliaddo\b',
    'Loggro':          r'\bloggro\b',
    'Digisoft':        r'\bdigisoft\b',
    'Pacioli ERP':     r'\bpacioli(?:\s+erp)?\b',
    'Factin':          r'\bfactin\b',
    'GridPOS':         r'\bgridpos\b',
    'FactuPOS':        r'\bfactupos\b',
    'KOFacture':       r'\bkofacture\b',
    'Kontrolo':        r'\bkontrolo\b',
    'InfaCont':        r'\binfacont\b',
    'Zertix POS':      r'\bzertix(?:\s+pos)?\b',
    'ManguPos Retail': r'\bmangupos(?:\s+retail)?\b',
    'Softland ERP':    r'\bsoftland(?:\s+erp(?:\s+empresarial)?)?\b',
    # ── Tier 2 MX: barrido ChatGPT mayo 2026 ────────────────────────
    'TuConta.Cloud':   r'\btu[\s\-]?conta(?:\.cloud)?\b',
    'ContaFix':        r'\bcontafix\b',
    'Verifisca':       r'\bverifisca\b',
    'WinCaja':         r'\bwincaja\b',
    'BusinessBay':     r'\bbusinessbay\b',
    'Integra ERP':     r'\bintegra[\s\-]?erp\b',
    'BITSAR':          r'\bbitsar\b',
    'CuentIA':         r'\bcuent[\s\-]?ia\b',
    'Libertyfin':      r'\blibertyfin\b',
    'Coconut Control': r'\bcoconut[\s\-]?control\b',
    'Syska POS':       r'\bsyska(?:[\s\-]pos(?:[\s\-]v[\d.]+)?)?\b',
    'Abaccor':         r'\babaccor\b',
    'Tesio':           r'\btesio\b',
    'Uxi':             r'\buxi\b',
    'MXPyme':          r'\bmx[\s\-]?pyme\b',
    'Alendum ERP':     r'\balendum(?:[\s\-]erp)?\b',
    'NexFiscal':       r'\bnexfiscal\b',
    'CumpleAI':        r'\bcumple[\s\-]?ai\b',
    'Sicaja':          r'\bsicaja\b',
    'Controlisis ERP': r'\bcontrolisis(?:[\s\-]erp)?\b',
    'SenHub Factura':  r'\bsenhub(?:[\s\-]factura)?\b',
    'ConElFerretero':  r'\bconelferretero\b',
    'MYMS Software':   r'\bmyms(?:[\s\-]software)?\b',
    'Kladi':           r'\bkladi\b',
    'SimpliFac':       r'\bsimplifac(?:[\s\-](?:premium|business))?\b',
    'DaMap':           r'\bdamap\b',
    # ── Tier 3 MX: barrido exhaustivo ChatGPT mayo 2026 ──────────────
    'OS Manager POS':  r'\bos[\s\-]?manager(?:[\s\-]pos)?\b',
    'Vende Pro':       r'\bvende[\s\-]?pro\b',
    'FactuLink':       r'\bfactulink\b',
    'Angaflow':        r'\bangaflow\b',
    'Kordata':         r'\bkordata\b',
    'Contafiscal C2K': r'\bcontafiscal(?:[\s\-]c2k)?\b',
    'Sistema B4':      r'\bsistema[\s\-]?b4\b',
    'ContaDB':         r'\bcontadb\b',
    'XML Manager':     r'\bxml[\s\-]?manager\b',
    'Zionyx ERP':      r'\bzionyx(?:[\s\-]erp)?\b',
    'ExpertEasy ERP':  r'\bexperteasy(?:[\s\-]erp)?\b',
    'EverPOS':         r'\beverpos\b',
    'FacturaGo':       r'\bfacturago\b',
    'SIGA Contable':   r'\bsiga[\s\-]?contable(?:[\s\-]erp)?\b',
    'Contalinea':      r'\bcontalinea\b',
    'Cofers':          r'\bcofers\b',
    'Actiun':          r'\bactiun\b',
    'Wizerp':          r'\bwizerp\b',
    'Pixcua Suite':    r'\bpixcua(?:[\s\-]suite)?\b',
    'Soft Restaurant': r'\bsoft[\s\-]?restaurant\b',
    'Bsale':           r'\bbsale\b',
    'AdminCase':       r'\badmincase\b',
    'Domo Fiscal':     r'\bdomo[\s\-]?fiscal\b',
    'Kontia':          r'\bkontia\b',
    'FactuBot':        r'\bfactubot\b',
    'WMSPos':          r'\bwmspos\b',
    'Overseer POS':    r'\boverseer(?:[\s\-]pos)?\b',
    'APIFactura.mx':   r'\bapifactura(?:\.mx)?\b',
    'FiscalCloud':     r'\bfiscalcloud\b',
    'KEPLER ERP':      r'\bkepler(?:[\s\-]erp)?\b',
    'BeeuPos':         r'\bbeupos\b|\bbeeupos\b',
    'Facture App':     r'\bfacture[\s\-]?app\b',
    'ACTIF 7':         r'\bactif(?:[\s\-]7)?\b',
    # ── Tier 1 MX: marcas detectadas en respuestas reales MX ─────────
    'Si Factura':      r'\bsi[\s\-]?factur[ao]\b',
    'EdiFactMx':       r'\bedifact(?:mx)?\b',
    'SIFO':            r'\bsifo\b',
    'Contafy':         r'\bcontafy\b',
    'Factura.com':     r'\bfactura\.com\b',
    'Facturador SAT':  r'\bfacturador\s+sat\b',
    'Facturaly':       r'\bfacturaly\b',
    'Zoho Books':      r'\bzoho(?:\s+books)?\b',
    'Okticket':        r'\bokticket\b',
    'Crabi':           r'\bcrabi\b',
    'Sage':            r'\bsage\b',
    'Heru':            r'\bheru\b',
    'Sinube':          r'\bsinube\b',
    'Autofactura':     r'\bautofactura(?:\.app)?\b',
    'FactuFlash':      r'\bfactuflash\b',
    'ALPHA ERP':       r'\balpha[\s\-]?erp\b',
    'Oficina Web':     r'\boficina[\s\-]?web\b',
    'Operam ERP':      r'\boperam(?:\s+erp)?\b',
    'Contadigital':    r'\bcontadigital\b',
    # ── Tier 1 MX ERP genérico / enterprise ──────────────────────────
    'Odoo':            r'\bodoo\b',
    'SAP':             r'\bsap\b',
    'NetSuite':        r'\bnetsuite\b',
    'ClickBalance':    r'\bclickbalance\b',
    'Facturama':       r'\bfacturama\b',
    # ── Tier 1 MX adicional ───────────────────────────────────────────
    'Pulpos':          r'\bpulpos\b',
    'SICAR':           r'\bsicar\b',
    'ManagementPro':   r'\bmanagement[\s\-]?pro\b',
    'MyBusiness':      r'\bmy[\s\-]?business\b',
    'Eleventa':        r'\beleventa\b',
    # ── Tier 1 CO ─────────────────────────────────────────────────────
    'Vendty':          r'\bvendty\b',
    'World Office':    r'\bworld[\s\-]?office\b',
    'Helisa':          r'\bhelisa\b',
    'Cuenti':          r'\bcuenti\b',
    'ContaPyme':       r'\bcontapyme\b',
    'Treinta':         r'\btreinta\b',
    'Siesa':           r'\bsiesa\b',
    'TNS':             r'\btns\b',
    # ── Tier CO corregido (16-oct-2026): competidores reales detectados en
    #    respuestas históricas de Colombia que no tenían patrón de rastreo.
    'Dataico':         r'\bdataico\b',
    'Aleluya':         r'(?<![¡!])\baleluya\b',
    'Tributi':         r'\btributi\b',
    'Contoda':         r'\bcontoda\b',
    # ── Tier 1 CO nómina / RR.HH. ────────────────────────────────────
    'Buk':             r'\bbuk\b',
    'Factorial':       r'\bfactorial\b',
    'Nominapp':        r'\bnominapp\b',
    # ── Tier 2 CO: detectados en corrida mayo 2026 ────────────────────────
    'Wardian':         r'\bwardian\b',
    'Yearvis POS':     r'\byearvis(?:[\s\-]pos)?\b',
    'Kontador':        r'\bkontador\b',
    'Mister Robot':    r'\bmister[\s\-]?robot\b',
    'Alysa Cloud':     r'\balysa(?:[\s\-]cloud)?\b',
    'Regtrix':         r'\bregtrix\b',
    'GouJana':         r'\bgoujana\b',
    'Finantic':        r'\bfinantic\b',
    'Meganomina':      r'\bmeganomin[ao]\b',
    'TECNOPOS':        r'\btecnopos\b',
    'MiPOS Digital':   r'\bmipos(?:[\s\-]digital)?\b',
    'OficinaPro':      r'\boficinapro\b',
    'Fudo':            r'\bfudo\b',
    'Datak':           r'\bdatak\b',
    'Posfac':          r'\bposfac\b',
    'VistroPOS':       r'\bvistro[\s\-]?pos\b',
    'Kontalid':        r'\bkontalid\b',
    'Pluss100':        r'\bpluss[\s\-]?100\b',
    'FacturaColombia': r'\bfactura[\s\-]?colombia\b',
    'Facturatech':     r'\bfacturatech\b',
    'PhantomApp':      r'\bphantom[\s\-]?app\b',
    # ── Tier 3 CO: barrido completo mayo 2026 ─────────────────────────
    'VeinteGeras':     r'\bveintegeras\b',
    'Lemp':            r'\blemp\b',
    'Bitácora':        r'\bbit[aá]kora\b',
    'J2 Software POS': r'\bj2[\s\-]?software(?:[\s\-]pos(?:[\s\-]multisucursal)?)?\b',
    'Scrampi':         r'\bscrampi\b',
    'Innapsis':        r'\binnapsis\b',
    'Factum':          r'\bfactum(?:[\s\-]?fe)?\b',
    'Factronik':       r'\bfactronik\b',
    'ContaCol':        r'\bcontacol\b',
    'Zoenube':         r'\bzoenube\b',
    'Ally360':         r'\bally[\s\-]?360\b',
    'Korapos':         r'\bkorapos\b',
    'NexoGestión':     r'\bnexo[\s\-]?gesti[oó]n\b',
    'Farmatízate POS': r'\bfarmat[ií]zate(?:[\s\-]pos)?\b',
    'Afacturar':       r'\bafacturar\b',
    'FACNET':          r'\bfacnet\b',
    'Tribualdía':      r'\btribual(?:d[ií]a)?\b',
    'Zenter':          r'\bzenter\b',
    'Sygna':           r'\bsygna\b',
    'Rippling':        r'\brippling\b',
    'Payfit':          r'\bpayfit\b',
    # ── Tier 4 CO: barrido ChatGPT mayo 2026 ──────────────────────────
    'Runa':            r'\bruna\b',
    'EDICOM':          r'\bedicom\b',
    'TecsiPOS':        r'\btecsi[\s\-]?pos\b',
    'TiendaUP':        r'\btienda[\s\-]?up\b',
    'Galaxia POS':     r'\bgalaxia(?:[\s\-]pos)?\b',
    'Mayora POS':      r'\bmayora(?:[\s\-]pos(?:[\s\-]prime)?)?\b',
    'Extragerto':      r'\bextragerto\b',
    'Siivro':          r'\bsiivro\b',
    'MiRemuner':       r'\bmiremuner\b',
    'ADP Run':         r'\badp[\s\-]?run\b',
    'SYSplus':         r'\bsys[\s\-]?plus\b',
    'ADEstock':        r'\badestock\b',
    'Firmflow':        r'\bfirmflow\b',
    'Nexus ERP':       r'\bnexus[\s\-]?(?:erp|software|co)?\b',
    # ── Tier 1 DO ─────────────────────────────────────────────────────
    'FacturandoRD':      r'\bfacturando[\s\-]?rd\b',
    'ProVenta':          r'\bproventa\b',
    'ARCADIGPOS':        r'\barcadigpos\b',
    'Xoe':               r'\bxoe\b',
    'Cashflow':          r'\bcashflow(?:\.do)?\b',
    'Alanube':           r'\balanube\b',
    'The Factory HKA':   r'\bfactory[\s\-]?hka\b',
    'NominaRD':          r'\bnomina[\s\-]?rd\b',
    'Csuite ERP':        r'\bcsuite(?:[\s\-]erp)?\b',
    'GyleERP':           r'\bgyle[\s\-]?erp\b',
    # ── Tier 2 DO: detectados en corrida mayo 2026 ────────────────────
    'eFactRD':           r'\befact[\s\-]?rd\b',
    'Digimart':          r'\bdigimart\b',
    'VG Fiscal Pro':     r'\bvg[\s\-]?fiscal(?:[\s\-]pro)?\b',
    'ContaCloud JD':     r'\bcontacloud(?:[\s\-]jd)?\b',
    'RomaySoft':         r'\bromaysoft\b',
    'Virtual Tax Boss':  r'\bvirtual[\s\-]?tax[\s\-]?boss\b',
    'DGMax':             r'\bdgmax\b',
    'Axentra':           r'\baxentra\b',
    'EF2':               r'\bef2\b',
    'PuntoOS':           r'\bpunto[\s\-]?os\b',
    'NomiNard':          r'\bnominard\b',
    'PosNeto':           r'\bposneto\b',
    'SJ Software':       r'\bsj[\s\-](?:software|erp|sistema)\b|\bsj\.com\.do\b',
    'iErene':            r'\bierene\b',
    'Galileo':           r'\bgalileo(?:[\s\-]contabilidad)?\b',
    'Neto HQ':           r'\bneto[\s\-]?hq\b|\bnetohq\b',
    'ContaSis':          r'\bcontasis\b',
    'VentasCloud':       r'\bventascloud\b',
    'KompletCloud':      r'\bkomplet(?:[\s\-]cloud)?\b',
    'Contablish':        r'\bcontablish\b',
    'TotalDoc':          r'\btotaldoc\b',
    'AdmCloud':          r'\badmcloud\b',
    'Cloudya':           r'\bcloudya\b',
    'SASF Systems':      r'\bsasf(?:[\s\-]systems)?\b',
    'Sistema Monica':    r'\bsistema[\s\-]m[oó]nica\b|\bm[oó]nica[\s\-](?:erp|software|contabilidad)\b',
    'eDocPyme':          r'\bedoc[\s\-]?pyme\b',
    'POSitive Solutions': r'\bpos[\s\-]?itive[\s\-]?solutions\b',
    'PointMeUp':         r'\bpointmeup\b',
    'TalentSuite':       r'\btalentsuite\b',
    'MicroMZA':          r'\bmicromza\b',
    'TotalizaPOS':       r'\btotaliza[\s\-]?pos\b',
    'TitanPOS':          r'\btitan[\s\-]?pos\b',
    'ERPly':             r'\berply\b',
    'Oniux':             r'\boniux\b',
    'BillHub':           r'\bbillhub\b',
    'TuFacturaRD':       r'\btu[\s\-]?factura[\s\-]?rd\b',
    'Terminal X':        r'\bterminal[\s\-]?x\b',
    'XG HCM':            r'\bxg[\s\-]?hcm\b',
    'BeautySoft':        r'\bbeautysoft\b',
    'Zentrix ERP':       r'\bzentrix(?:[\s\-]erp)?\b',
    'SolutionTIC':       r'\bsolutiontic\b',
    'NominalRD':         r'\bnominal[\s\-]?rd\b',
    'FreshBooks':        r'\bfreshbooks\b',
    'MSeller':           r'\bmseller\b',
    'FacturaSuite':      r'\bfacturasuite\b',
    'Facturoo':          r'\bfacturoo\b',
    'WebPOS':            r'\bwebpos\b',
    'Contapp Digital':   r'\bcontapp(?:[\s\-]digital)?\b',
    'Voxel Caribe':      r'\bvoxel(?:[\s\-]caribe)?\b',
    'eFactura':          r'\befactura(?!\s*cr\b)\b',
    'ECF3':              r'\becf[\s\-]?3\b',
    # Herramienta GRATUITA del ente fiscal (DIAN/SAT/Hacienda). El nombre a
    # persistir depende del país (COUNTRY_BRAND_NAMES). Debe cubrir las formas
    # REALES usadas en respuestas: «Facturador Gratuito DIAN», «Facturación
    # Gratuita DIAN», «Servicio de Facturación Gratuito de la DIAN» y
    # «Facturador DIAN» a secas. NO debe capturar planes gratuitos comerciales
    # («tiene facturación gratuita y planes pagos»), por eso la forma
    # «facturación gratuita» exige referencia al ente fiscal en la misma frase.
    'Facturador DGII':   (r'(?<![/\-])\bfacturador[\s\-]+gratuit\w*\b'
                          r'|(?<![/\-])\bfacturador[\s\-]+(?:dian|sat|hacienda)\b'
                          r'|(?<![/\-])\bfacturaci[oó]n[\s\-]+gratuit\w*[^.\n]{0,40}?\b(?:dian|sat|hacienda)\b'
                          r'|\b(?:dian|sat|hacienda)\b[^.\n]{0,40}?(?<![/\-])\bfacturaci[oó]n[\s\-]+gratuit\w*'),
    'Vagaro':            r'\bvagaro\b',
    'Emporio':           r'\bemporio\b',
    'Polaris EDI':       r'\bpolaris(?:[\s\-]edi)?\b',
    'Jassway':           r'\bjassway\b',
    # ── Tier 1 CR ─────────────────────────────────────────────────────
    'GTI':               r'\bgti\b',
    'Qupos':             r'\bqupos\b',
    'PROCOM':            r'\bprocom\b',
    'Facturele':         r'\bfact[u\xfa]rele\b',
    'Dora':              r'\bdora(?:\.cr)?\b',
    'Tico Factura':      r'\btico[\s\-]?factura\b',
    'Facturar CR':       r'\bfacturar[\s\-]?cr\b|\bfacturar\.cr\b',
    'FinanzaPro':        r'\bfinanza[\s\-]?pro\b',
    'FacturaProfesional': r'\bfactura[\s\-]?profesional(?:\.com)?\b',
    # Separador obligatorio: sin él, la palabra común «gestión» se leía como la marca.
    'G-Estión':          r'\bg[\-\s]esti[oó]n\b',
    'FacturaYa':        r'\bfactura[\s\-]?ya\b',
    # ── Tier A CR (alta frecuencia en AIO+ChatGPT) ────────────────────
    'e-FacturaCR':       r'\be[\-\s]?factura[\s\-]?cr\b',
    'Facture.cr':        r'\bfacture\.cr\b|\bfacture\s+cr\b',
    'Factelec CR':       r'\bfactelec(?:[\s\-]+cr)?\b',
    'Infinitech':        r'\binfinitech\b',
    'Factoa':            r'\bfactoa\b',
    # ── Tier B CR (frecuencia media) ──────────────────────────────────
    'IOplat':            r'\bioplat\b',
    'FACTURATica':       r'\bfactura[\s\-]?tica\b',
    'Integra Factura':   r'\bintegra[\s\-]?factura\b',
    'PosFactura':        r'\bpos[\s\-]?factura\b',
    'Talentify':         r'\btalentify\b',
    'SoftDial ERP':      r'\bsoftdial(?:[\s\-]erp(?:[\s\-]costa[\s\-]rica)?)?\b',
    'Lúcida':            r'\bl[u\xfa]cida\b',
    'Mentesis':          r'\bmentesis\b',
    'DAC Solutions':     r'\bdac[\s\-](?:solutions|facturaci[o\xf3]n)\b',
    # ── Tier C CR: detectados en corrida mayo 2026 ────────────────────
    'Kontafico':         r'\bkontafico\b',
    'FACBOX':            r'\bfacbox\b',
    'TuERP.tech':        r'\btuerptech\b|\btuERP\.tech\b|\btu[\s\-]?erp(?:\.tech)?\b',
    'FactuGo':           r'\bfactugo\b',
    'Facturitica':       r'\bfacturitica\b',
    'Jupiter POS':       r'\bjupiter[\s\-]?pos\b',
    'SisQuetzal':        r'\bsisquetzal\b',
    'AnnualPOS':         r'\bannual[\s\-]?pos\b',
    'Nominar':           r'\bnominar\b',
    'Siru Conta':        r'\bsir[u\xfa][\s\-]?conta\b',
    'COMFIAR':           r'\bcomfiar\b',
    'Puntia':            r'\bpuntia\b',
    'Secure Accounting': r'\bsecure[\s\-]?accounting\b',
    'TicoPlanillas':     r'\btico[\s\-]?planillas\b',
    'TicoFacturaCR':     r'\bticofactura[\s\-]?cr\b',
    'TRIBU-CR':          r'\btribu[\s\-]?cr\b',
    'TicoPOS':           r'\btico[\s\-]?pos\b',
    'SoluPro':           r'\bsolupro\b',
    'NOVUS ERP':         r'\bnovus[\s\-]?erp\b',
    'MiFactura CR':      r'\bmifactura[\s\-]?cr\b',
    'TuFactura.cr':      r'\btufactura\.cr\b|\btufactura[\s\-]cr\b',
    'CRPOS':             r'\bcrpos\b',
    'Medica Digital':    r'\bmedica[\s\-]?digital\b',
    'ITS Software':      r'\bits[\s\-]software\b',
    'Planillas Avantix': r'\bavantix(?:[\s\-]one)?\b',
    'NomiHR':            r'\bnomihr\b',
    'MS Dynamics 365 BC': r'\bdynamics[\s\-]?365[\s\-]?(?:business[\s\-]?central)?\b|microsoft[\s\-]dynamics\b',
    'TMS EasyTrip':      r'\beasytrip\b|\btms[\s\-]?easytrip\b',
    'Logical Data':      r'\bldcom\b|\blogical[\s\-]?data\b',
    'TeicoPOS':          r'\bteico[\s\-]?pos\b',
    'AFECR':             r'\bafecr\b',
    'Smart Strategy':    r'\bsmart[\s\-]?strategy\b',
    'TecApro':           r'\btecapro\b|\bsws[\s\-](?:de[\s\-])?tecapro\b',
    'Contador Millenium': r'\bcontador[\s\-]?mill?enium\b|technosoft[\s\-]contador\b',
    'Facturacion.co.cr': r'\bfacturacion\.co\.cr\b',
    'Cubo':              r'\bcubo(?:[\s\-]erp|[\s\-]contabilidad)?\b',
    'Planilla Profesional': r'\bplanilla[\s\-]?profesional\b',
}

ALEGRA_BRAND = 'Alegra'

# Aliases genéricos cuyo nombre de marca depende del país del prompt.
# «facturador gratuito» es la herramienta gratuita del ente fiscal de cada país;
# el nombre del catálogo ('Facturador DGII') se mantiene para DO y cualquier
# país no listado, así el histórico de DO no cambia.
COUNTRY_BRAND_NAMES = {
    'Facturador DGII': {
        'MX': 'Facturador SAT',
        'CO': 'Facturador DIAN',
        'CR': 'Facturador Hacienda',
    },
}


def country_brand_name(brand: str, country_id) -> str:
    """Nombre de marca a persistir para `brand` en `country_id`."""
    return COUNTRY_BRAND_NAMES.get(brand, {}).get(str(country_id or '').upper(), brand)


# ── Helpers ───────────────────────────────────────────────────────────────────

def extract_domain(url: str) -> str:
    """Extrae el dominio base de una URL."""
    try:
        netloc = urlparse(url).netloc.lower()
        if netloc.startswith('www.'):
            netloc = netloc[4:]
        return netloc.split('?')[0].split('#')[0]
    except Exception:
        return ''


def is_ecosystem(domain: str) -> tuple:
    """Retorna (True, brand) si el dominio pertenece al ecosistema Alegra."""
    domain = domain.lower()
    if domain in ECOSYSTEM_DOMAINS:
        return True, ECOSYSTEM_DOMAINS[domain]
    # Subdominios de alegra.com
    if domain.endswith('.alegra.com') or domain == 'alegra.com':
        return True, 'Alegra'
    return False, ''


def parse_citations(raw: str) -> list:
    """
    Parsea raw_citations_json.
    El TSV tiene comillas dobles escapadas (estándar CSV): "" → "
    """
    if not raw or (isinstance(raw, float)):
        return []
    # pandas puede dejar el valor como string con "" interiores
    try:
        return json.loads(raw)
    except Exception:
        try:
            cleaned = raw.replace('""', '"')
            if cleaned.startswith('"') and cleaned.endswith('"'):
                cleaned = cleaned[1:-1]
            return json.loads(cleaned)
        except Exception:
            return []


def parse_batch_date(batch_id: str) -> date:
    try:
        return datetime.strptime(batch_id[:8], '%Y%m%d').date()
    except Exception:
        return date.today()


def batch_month(batch_id: str) -> str:
    d = parse_batch_date(batch_id)
    return d.strftime('%Y-%m')


def batch_quarter(batch_id: str) -> str:
    d = parse_batch_date(batch_id)
    q = (d.month - 1) // 3 + 1
    return f'{d.year}-Q{q}'


def extract_list_order(text: str) -> dict:
    """
    Intenta extraer ranking real desde listas numeradas (estrategia A+).

    Cubre formatos comunes de ChatGPT y Google AIO:
        1. Marca        1) Marca        ## 1. Marca
        **1.** Marca    1 - Marca       1: Marca

    Reglas:
    - Solo la PRIMERA marca encontrada por línea numerada.
    - Una marca no puede recibir dos números distintos.
    - Retorna {} si no se detecta ninguna lista numerada con marcas.
    """
    ranked = {}
    lines = _analysis_text(text).split('\n')   # «## 2\. Marca» → «## 2. Marca»

    # Patrón de línea numerada — cubre los formatos más frecuentes
    num_line_re = re.compile(
        r'^\s*#{0,3}\s*\*{0,2}(\d+)[.):\-]\s*\*{0,2}',
        re.IGNORECASE
    )

    for line in lines:
        m = num_line_re.match(line)
        if not m:
            continue
        num = int(m.group(1))
        line_l = line.lower()

        # Solo la primera marca (por posición) en esta línea numerada
        first_brand = None
        first_pos   = len(line_l)

        for brand, pattern in BRAND_PATTERNS.items():
            if brand in ranked:
                continue                    # ya asignada en línea anterior
            bm = re.search(pattern, line_l)
            if bm and bm.start() < first_pos:
                first_brand = brand
                first_pos   = bm.start()

        if first_brand:
            ranked[first_brand] = num

    return ranked


def extract_table_order(text: str) -> dict:
    """
    Detecta marcas en tablas markdown.
    Formato objetivo: | **Marca** | col2 | col3 |
    El orden de aparición de filas de DATOS = rank (1-based).

    Reglas:
    - Salta todas las filas antes del separador |---| (encabezados).
    - Ignora el propio separador |---|.
    - Solo la primera marca encontrada en la primera celda de cada fila de datos.
    - Una marca no puede recibir dos rangos distintos.

    El salto de encabezado es crítico para AIO: Google pone URLs de citas
    en la primera celda del header, lo que causaba falsos positivos de ranking.
    """
    ranked         = {}
    rank           = 0
    past_separator = False          # solo contar filas DESPUÉS del |---|

    table_row_re  = re.compile(r'^\s*\|')
    separator_re  = re.compile(r'^\s*\|[\s\|\-:]+\|')
    first_cell_re = re.compile(r'^\s*\|([^|]+)')

    for line in text.split('\n'):
        if not table_row_re.match(line):
            continue
        if separator_re.match(line) and re.search(r'-{2,}', line):
            past_separator = True
            continue                            # fila separadora |---|---|
        if not past_separator:
            continue                            # fila de encabezado → ignorar
        cm = first_cell_re.match(line)
        if not cm:
            continue
        cell  = cm.group(1).lower()
        # Buscar primera marca en la primera celda
        first_brand = None
        first_pos   = len(cell)
        for brand, pattern in BRAND_PATTERNS.items():
            if brand in ranked:
                continue
            bm = re.search(pattern, cell)
            if bm and bm.start() < first_pos:
                first_brand = brand
                first_pos   = bm.start()
        if first_brand:
            rank += 1
            ranked[first_brand] = rank

    return ranked


def extract_bold_order(text: str) -> dict:
    """
    Detecta marcas en cualquier token **Marca** del texto (inline o inicio de línea).

    Cubre dos formatos AIO principales:
      A) Encabezados de sección al inicio de línea:
            **Odoo Contabilidad**
            Odoo es una suite...
      B) Marcas inline en prosa (dominante en DO/CR):
            Para PYMEs, **[Alegra](url)** y **[Siigo](url)** lideran...

    Reglas:
    - Escanea TODOS los tokens **…** en el texto, en orden de aparición.
    - Tokens >80 caracteres se ignoran (texto decorativo / párrafos en bold).
    - El orden de primera aparición = rank (1-based).
    - Una marca no puede recibir dos rangos distintos.
    """
    ranked   = {}
    rank     = 0
    bold_re  = re.compile(r'\*\*(.+?)\*\*')   # inline: sin ^ ni MULTILINE

    for m in bold_re.finditer(text):
        cell = m.group(1)
        if len(cell) > 80:          # saltar texto decorativo largo
            continue
        # Si el token es un link markdown **[texto](url)**, extraer solo el texto
        link_m = re.match(r'\[(.+?)\]', cell)
        if link_m:
            cell = link_m.group(1)
        cell = cell.lower()
        first_brand = None
        first_pos   = len(cell)
        for brand, pattern in BRAND_PATTERNS.items():
            if brand in ranked:
                continue
            bm = re.search(pattern, cell)
            if bm and bm.start() < first_pos:
                first_brand = brand
                first_pos   = bm.start()
        if first_brand:
            rank += 1
            ranked[first_brand] = rank

    return ranked


BRAND_EXTRACTOR_VERSION = 'brand_extractor_v1.2'

# Escapes Markdown que el scraper de ChatGPT empezó a emitir en oct-2026
# («## 1\. Marca», «Cierre\:»). Solo se quitan para analizar; el texto
# original que se guarda en `respuestas` no se toca.
_MD_ESCAPE_RE  = re.compile(r'\\([\\`*_{}\[\]()#+\-.!:|>~])')
_MD_LINK_RE    = re.compile(r'\]\([^)\s]*(?:\s+"[^"]*")?\)')
_BARE_URL_RE   = re.compile(r'https?://\S+')


def _analysis_text(text: str) -> str:
    """Texto para análisis: sin escapes Markdown (conserva las líneas)."""
    return _MD_ESCAPE_RE.sub(r'\1', text)


def _mention_text(text: str) -> str:
    """Texto para menciones: sin destinos de enlaces ni URLs sueltas.

    El texto visible de un enlace ([Siigo](...)) sí cuenta; el dominio de
    destino de una cita no es una mención.
    """
    t = _MD_LINK_RE.sub(']', text)
    return _BARE_URL_RE.sub(' ', t).lower()


def analyze_brands(text: str, country_id: str = None) -> dict:
    """
    Separa dos salidas por respuesta:

      mentions → set de marcas del catálogo que aparecen en el contenido,
                 independiente de si hay lista/tabla/negritas.
      order    → {brand: valor ordenable} solo para marcas con posición.

    Orden (Estrategia A+, sin cambio de método):
      1. Lista numerada        → rank real (extract_list_order)
      2. Tabla markdown        → rank por fila (extract_table_order)
      3. Bloques **Marca**     → rank por orden de aparición (extract_bold_order)
      4. Fallback              → posición de primer carácter como proxy
    Si una estrategia estructural da orden, las marcas mencionadas fuera de
    esa estructura quedan SIN posición (no se les inventa una).
    """
    out = {'mentions': set(), 'order': {}, 'method': None,
           'extractor_version': BRAND_EXTRACTOR_VERSION}
    if not text:
        return out

    clean = _analysis_text(text)
    mention_l = _mention_text(clean)
    out['mentions'] = {b for b, pat in BRAND_PATTERNS.items() if re.search(pat, mention_l)}

    for method, fn in (('numbered_list', extract_list_order),
                       ('table', extract_table_order),
                       ('bold', extract_bold_order)):
        order = fn(clean)
        if order:
            out['order'], out['method'] = order, method
            break
    else:
        out['order'] = {b: m.start() for b in out['mentions']
                        for m in [re.search(BRAND_PATTERNS[b], mention_l)]}
        out['method'] = 'first_appearance' if out['order'] else None

    # Una posición siempre implica mención (p. ej. marca dentro de **[Marca](url)**).
    out['mentions'] |= set(out['order'])

    if country_id:
        out['mentions'] = {country_brand_name(b, country_id) for b in out['mentions']}
        out['order'] = {country_brand_name(b, country_id): v for b, v in out['order'].items()}
    return out


def detect_brands(text: str) -> dict:
    """
    Compatibilidad: {brand: valor ordenable} de las marcas con posición.
    Las menciones completas están en analyze_brands(text)['mentions'].
    """
    return analyze_brands(text)['order']


# ── Procesamiento de grupo (batch × prompt × motor) ──────────────────────────

_GOTO_URL = re.compile(r'^https?://(?:www\.)?google\.[a-z.]+/goto\?', re.I)


def counted_domain(cit: dict) -> str:
    """Dominio que cuenta en métricas y en `dominios` (variante B, ruta c).

    Un enlace google.com/goto solo cuenta si el proveedor informó el host
    (domain_method == 'reference_source_domain'); los demás (goto-unresolved,
    heurísticos, o goto antiguos sin método) quedan fuera del numerador y del
    denominador.

    Desde diciembre de 2026, extract_aio_citations (con period >= 2026-12)
    etiqueta las URLs directas a una envoltura de Google con domain_method
    DIRECT_URL_GOOGLE y el centinela EXCLUDED_GOOGLE; aquí no se cuentan.
    El método provider_source_google solo vive en domain_c_method de un goto
    (domain_method queda 'unresolved' y el domain es UNRESOLVED_GOTO), así
    que no se filtra por ese nombre. Las filas de noviembre, sin esa etiqueta,
    no cambian si se rematerializan desde el JSON guardado.

    Metodología v2.7 (21/12/2026): gs_automation.goto_resolution reescribe cada
    goto antes de publicar. Paso 2 (goto_http) deja url/domain reales, así que
    cuenta como URL directa; paso 3 conserva reference_source_domain; paso 4
    (own_brand_source) y paso 5 (unresolved) no cuentan aquí. El paso 4 suma
    solo al numerador de citation_rate, en process_group.
    """
    if is_own_brand_no_host(cit):
        return ''
    url = cit.get('url', '') or ''
    if _GOTO_URL.match(url) and cit.get('domain_method') != 'reference_source_domain':
        return ''
    if cit.get('domain_method') == DIRECT_URL_GOOGLE:
        return ''
    domain = (cit.get('domain', '') or '').lower().strip()
    if domain in (UNRESOLVED_GOTO, EXCLUDED_GOOGLE):
        return ''
    if not domain:
        domain = extract_domain(url)
    return domain


def process_group(group_df: pd.DataFrame) -> dict:
    rows = group_df.to_dict('records')
    r0 = rows[0]

    batch_id        = r0['batch_id']
    prompt_id       = r0['prompt_id']
    model_source    = r0['model_source']
    country_id      = r0['country_id']
    product_category = r0['product_category']
    funnel_stage    = r0['funnel_stage']
    source_raw      = r0.get('source_producto_raw', '') or ''
    prompt_text     = r0['prompt_text']
    # CSVs anteriores a 2026-09-21 no traen esta columna.
    # Desde 23/11/2026 el valor viene por réplica. Solo cuentan las réplicas
    # exitosas; dentro de ellas manda el valor del proveedor
    # (modelo_fuente == 'proveedor') y el centinela solo si ninguna réplica
    # trae valor del proveedor. Si quedan varios valores, NULL (el aviso lo
    # emite publication_quality).
    def _modelo(r):
        v = r.get('modelo_detectado')
        return v.strip() if isinstance(v, str) and v.strip() else None
    _ok = [r for r in rows if r.get('status') == 'success']
    _vals = {_modelo(r) for r in _ok if r.get('modelo_fuente') == 'proveedor'} - {None}
    if not _vals:
        _vals = {_modelo(r) for r in _ok} - {None}
    modelo_detectado = next(iter(_vals)) if len(_vals) == 1 else None

    bdate   = parse_batch_date(batch_id)
    bmonth  = batch_month(batch_id)
    bqtr    = batch_quarter(batch_id)

    successful = [r for r in rows if r.get('status') == 'success']
    num_replicates = len(rows)
    num_success    = len(successful)

    # ── RESPUESTAS ────────────────────────────────────────────────────────────
    respuestas_list = []
    for r in rows:
        respuestas_list.append({
            'batch_id':           batch_id,
            'prompt_id':          prompt_id,
            'model_source':       model_source,
            'replicate_id':       int(r['replicate_id']),
            'raw_response_text':  r.get('raw_response_text', '') or '',
            'raw_citations_json': r.get('raw_citations_json', '') or '',
        })

    # ── DETECCIÓN DE MARCAS POR RÉPLICA ───────────────────────────────────────
    # mention_sets[i] = marcas mencionadas en la réplica i (presencia)
    # rank_maps[i]    = {brand: rank} solo de las marcas con posición en la réplica i
    # Presencia y posición son independientes: una marca puede estar en
    # mention_sets sin estar en rank_maps (mención sin posición → rank NULL).
    mention_sets = []
    rank_maps = []
    for r in successful:
        analysis = analyze_brands(r.get('raw_response_text', '') or '', country_id)
        sorted_brands = sorted(analysis['order'].items(), key=lambda x: x[1])
        rank_map = {brand: idx + 1 for idx, (brand, _) in enumerate(sorted_brands)}
        rank_maps.append(rank_map)
        mention_sets.append(analysis['mentions'])

    all_brands = set(b for ms in mention_sets for b in ms)
    ranked_brands = set(b for rm in rank_maps for b in rm)

    # ── MÉTRICAS DE ALEGRA ────────────────────────────────────────────────────
    alegra_mentions = 0
    alegra_ranks    = []

    for i, r in enumerate(successful):
        # Same visible-text presence used by marcas; a citation URL is not a mention.
        if ALEGRA_BRAND in mention_sets[i]:
            alegra_mentions += 1
        if i < len(rank_maps) and ALEGRA_BRAND in rank_maps[i]:
            alegra_ranks.append(rank_maps[i][ALEGRA_BRAND])

    mention_rate      = round(alegra_mentions / num_success, 4) if num_success else 0.0
    consistency_score = round(alegra_mentions / num_success * 100, 2) if num_success else 0.0
    avg_rank_alegra   = round(sum(alegra_ranks) / len(alegra_ranks), 2) if alegra_ranks else None
    # Posición relativa sobre las marcas CON posición: las menciones contextuales
    # (sin posición) no deben inflar el denominador.
    avg_pos_pct_alegra = (
        round(avg_rank_alegra / len(ranked_brands), 4)
        if avg_rank_alegra and ranked_brands else None
    )

    # ── MARCAS (agregadas) ────────────────────────────────────────────────────
    # Iteración determinista (set → sorted) para que la salida NO dependa de
    # PYTHONHASHSEED. El orden de las filas de marcas tampoco es una métrica.
    marcas_list = []
    ranks_by_brand = {}  # brand -> ranks por réplica (solo réplicas con posición)

    for brand in sorted(all_brands):
        ranks = [rm[brand] for rm in rank_maps if brand in rm]
        n_mentioned = sum(1 for ms in mention_sets if brand in ms)
        rank_avg = round(sum(ranks) / len(ranks), 2) if ranks else None
        presence_pct = round(n_mentioned / num_success * 100, 2) if num_success else 0.0

        marcas_list.append({
            'batch_id':            batch_id,
            'batch_date':          bdate,
            'prompt_id':           prompt_id,
            'country_id':          country_id,
            'model_source':        model_source,
            'funnel_stage':        funnel_stage,
            'product_category':    product_category,
            'brand_name':          brand,
            'brand_rank_avg':      rank_avg,
            'brand_presence_pct':  presence_pct,
            'brand_mentions_total': n_mentioned,
            'brand_ranks_by_rep':  json.dumps(ranks),
            'is_top_brand':        False,   # se actualiza abajo (co-liderazgo)
            'is_alegra':           (brand == ALEGRA_BRAND),
        })

        if ranks:
            ranks_by_brand[brand] = ranks

    # Soporte mínimo: solo compiten marcas con posición en la MAYORÍA de las
    # réplicas exitosas (3→2, 2→2, 1→1); si ninguna cumple, top_brand = NULL.
    # Co-liderazgo determinista: TODOS los brand con el promedio exacto mínimo
    # (racional, nunca redondeado) son líderes; un empate se expresa como
    # 'Empate: A y B' en top_brand (sin pseudo-marca). Ver gs_leadership.py.
    leader_scores = gs_leadership.supported_scores(ranks_by_brand, num_success)
    leaders, min_score = gs_leadership.resolve_co_leaders(leader_scores)
    leader_set = set(leaders)
    for m in marcas_list:
        m['is_top_brand'] = (m['brand_name'] in leader_set)

    top_brand_name = gs_leadership.format_top_brand_label(leaders)
    top_brand_rank = round(float(min_score), 2) if min_score is not None else None

    # ── DOMINIOS Y CITACIONES ─────────────────────────────────────────────────
    domain_counts = {}   # domain → total_cites (sumado a través de réplicas)

    for r in successful:
        citations = parse_citations(r.get('raw_citations_json', ''))
        for cit in citations:
            # google_aio tiene campo 'domain'; chatgpt_search solo tiene 'url'
            domain = counted_domain(cit)
            if domain:
                domain_counts[domain] = domain_counts.get(domain, 0) + 1

    total_cites = sum(domain_counts.values())

    # citation_rate: % de réplicas donde al menos un dominio ecosistema es citado
    eco_cites_total = 0
    ext_cites_total = 0
    citation_rate_replicas = 0

    for r in successful:
        citations = parse_citations(r.get('raw_citations_json', ''))
        replica_has_eco = False
        for cit in citations:
            if is_own_brand_no_host(cit):
                # v2.7 paso 4: goto con fuente "Alegra" sin host recuperable.
                replica_has_eco = True
                continue
            domain = counted_domain(cit)
            if not domain:
                continue
            eco, _ = is_ecosystem(domain)
            if eco:
                replica_has_eco = True
        if replica_has_eco:
            citation_rate_replicas += 1

    citation_rate = round(citation_rate_replicas / num_success, 4) if num_success else 0.0

    dominios_list = []
    for domain, cnt in domain_counts.items():
        eco, eco_brand = is_ecosystem(domain)
        if eco:
            eco_cites_total += cnt
        else:
            ext_cites_total += cnt

        dominios_list.append({
            'batch_id':       batch_id,
            'batch_date':     bdate,
            'prompt_id':      prompt_id,
            'country_id':     country_id,
            'model_source':   model_source,
            'domain':         domain,
            'cite_count':     cnt,
            'is_ecosystem':   eco,
            'ecosystem_brand': eco_brand if eco else None,
        })

    eco_share_pct = round(eco_cites_total / total_cites * 100, 2) if total_cites else 0.0

    avg_brand_mentions = (
        round(sum(len(ms) for ms in mention_sets) / len(mention_sets), 2)
        if mention_sets else 0.0
    )
    avg_response_length = (
        round(sum(len(r.get('raw_response_text', '') or '') for r in successful) / num_success, 2)
        if num_success else 0.0
    )

    # ── MÉTRICAS (fila agregada) ───────────────────────────────────────────────
    metrica = {
        'batch_id':            batch_id,
        'batch_date':          bdate,
        'batch_month':         bmonth,
        'batch_quarter':       bqtr,
        'prompt_id':           prompt_id,
        'country_id':          country_id,
        'product_category':    product_category,
        'funnel_stage':        funnel_stage,
        'source_producto_raw': source_raw,
        'prompt_text':         prompt_text,
        'model_source':        model_source,
        'num_replicates':      num_replicates,
        'num_success':         num_success,
        'mention_rate':        mention_rate,
        'citation_rate':       citation_rate,
        'consistency_score':   consistency_score,
        'avg_brand_mentions':  avg_brand_mentions,
        'avg_response_length': avg_response_length,
        'avg_rank_alegra':     avg_rank_alegra,
        'avg_pos_pct_alegra':  avg_pos_pct_alegra,
        'ranks_alegra':        json.dumps(alegra_ranks),
        'eco_cites':           eco_cites_total,
        'ext_cites':           ext_cites_total,
        'total_cites':         total_cites,
        'eco_share_pct':       eco_share_pct,
        'top_brand':           top_brand_name,
        'top_brand_rank':      top_brand_rank,
        'modelo_detectado':    modelo_detectado,
    }

    return {
        'metrica':    metrica,
        'marcas':     marcas_list,
        'dominios':   dominios_list,
        'respuestas': respuestas_list,
    }


# ── Inserción a Supabase ──────────────────────────────────────────────────────

def upsert_table(cur, table: str, rows: list, conflict_cols: list, do_update: bool = False):
    if not rows:
        return 0
    cols = list(rows[0].keys())
    vals = [[r[c] for c in cols] for r in rows]
    conflict = ', '.join(conflict_cols)
    if do_update:
        update_cols = [c for c in cols if c not in conflict_cols]
        update_clause = ', '.join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES %s "
            f"ON CONFLICT ({conflict}) DO UPDATE SET {update_clause}"
        )
    else:
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES %s "
            f"ON CONFLICT ({conflict}) DO NOTHING"
        )
    execute_values(cur, sql, vals)
    return len(vals)


def insert_to_supabase(conn, results: list):
    cur = conn.cursor()

    all_metricas  = [r['metrica']    for r in results]
    all_marcas    = [m for r in results for m in r['marcas']]
    all_dominios  = [d for r in results for d in r['dominios']]
    all_respuestas = [resp for r in results for resp in r['respuestas']]

    n_met  = upsert_table(cur, 'metricas',  all_metricas,  ['batch_id', 'prompt_id', 'model_source'], do_update=True)
    n_mar  = upsert_table(cur, 'marcas',    all_marcas,    ['batch_id', 'prompt_id', 'model_source', 'brand_name'],  do_update=True)
    n_dom  = upsert_table(cur, 'dominios',  all_dominios,  ['batch_id', 'prompt_id', 'model_source', 'domain'],      do_update=True)
    n_resp = upsert_table(cur, 'respuestas', all_respuestas, ['batch_id', 'prompt_id', 'model_source', 'replicate_id'], do_update=True)

    conn.commit()
    cur.close()

    print(f"  metricas:   {n_met} filas")
    print(f"  marcas:     {n_mar} filas")
    print(f"  dominios:   {n_dom} filas")
    print(f"  respuestas: {n_resp} filas")


def insert_to_supabase_rest(results: list, dry_run: bool = False):
    """Mismo upsert que insert_to_supabase pero por HTTPS (PostgREST)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from gs_automation.db_rest import RestDbClient, KEY_COLS
    from gs_automation.db_factory import DEFAULT_SUPABASE_URL
    client = RestDbClient(os.environ.get('SUPABASE_URL') or DEFAULT_SUPABASE_URL,
                          os.environ['SUPABASE_SERVICE_KEY'], dry_run=dry_run)
    split = client._split(results)
    try:
        for t in ('metricas', 'marcas', 'dominios', 'respuestas'):
            n = client.upsert_rows(t, split[t], KEY_COLS[t])
            print(f"  {t}: {n} filas" + (" (dry-run, sin escribir)" if dry_run else ""))
        # Camino REST: única llamada de esta carga (main retorna sin pasar por el camino Postgres).
        _refresh_analytics_after_write(client, results, dry_run)
    finally:
        client.close()


def _refresh_analytics_after_write(db, results: list, dry_run: bool):
    """Refresca analytics.mv_prompt_domain_consistency tras escribir (nunca lanza)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from gs_automation.publish import refresh_analytics
    batches = ','.join(sorted({r['metrica']['batch_id'] for r in results}))
    res = refresh_analytics(db, None, batches, dry_run=dry_run)
    print(f"  analytics refresh: {res.get('status')}" + (f" ({res.get('error')})" if res.get('error') else ""))
    return res


# ── Main ──────────────────────────────────────────────────────────────────────

def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path, sep='\t', dtype=str, keep_default_na=False)
    df.columns = [c.strip() for c in df.columns]
    return df


def goto_v27_problems(df: pd.DataFrame) -> list:
    """Metodología v2.7: AIO no se publica con goto sin resolver ni bajo el 95 %.

    Revisa las réplicas exitosas de google_aio. Devuelve mensajes de error
    (lista vacía = se puede publicar). Remedio: correr antes
    `python -m gs_automation.goto_resolution <archivo>`.
    """
    if 'model_source' not in df.columns:
        return []
    aio = df[(df['model_source'] == 'google_aio') &
             (df['status'] == 'success' if 'status' in df.columns else True)]
    rows = [(r['batch_id'], parse_citations(r.get('raw_citations_json', '')))
            for r in aio.to_dict('records')]
    problems = []
    pend = Counter()
    for b, cits in rows:
        pend[b] += len(pending_gotos(cits))
    for b, n in sorted(pend.items()):
        if n:
            problems.append(f"lote {b}: {n} goto sin la cadena v2.7 "
                            f"(falta python -m gs_automation.goto_resolution)")
    for b, q in sorted(quality_by_batch(rows).items()):
        if not q['ok']:
            problems.append(f"lote {b}: goto resueltos por HTTP {q['http']}/{q['goto']} "
                            f"({q['pct']} % < {QUALITY_MIN_PCT} %)")
    return problems


def main(csv_paths: list, dry_run: bool = False):
    backend = (os.environ.get('GS_DB_BACKEND') or 'postgres').strip().lower()
    db_url = os.environ.get('DATABASE_URL')
    if backend == 'rest':
        if not os.environ.get('SUPABASE_SERVICE_KEY'):
            print("ERROR: GS_DB_BACKEND=rest requiere SUPABASE_SERVICE_KEY.")
            sys.exit(1)
    elif not db_url:
        print("ERROR: Define DATABASE_URL con el connection string de Supabase (puerto 6543).")
        sys.exit(1)

    print(f"Procesando {len(csv_paths)} archivo(s)...\n")

    all_results = []

    for path in csv_paths:
        print(f"Leyendo: {path}")
        try:
            df = load_csv(path)
        except Exception as e:
            print(f"  ERROR al leer: {e}")
            continue

        print(f"  {len(df)} filas encontradas")
        problems = goto_v27_problems(df)
        if problems:
            print("  ERROR v2.7 (no se publica nada de esta carga):")
            for msg in problems:
                print(f"    - {msg}")
            sys.exit(1)
        groups = df.groupby(['batch_id', 'prompt_id', 'model_source'], sort=False)

        for (batch_id, prompt_id, model_source), group_df in groups:
            print(f"  → {batch_id} / {prompt_id} / {model_source}  ({len(group_df)} réplicas)")
            try:
                result = process_group(group_df)
                all_results.append(result)
                m = result['metrica']
                print(f"     mention_rate={m['mention_rate']}  "
                      f"citation_rate={m['citation_rate']}  "
                      f"consistency={m['consistency_score']}  "
                      f"top_brand={m['top_brand']}")
            except Exception as e:
                print(f"     ERROR procesando grupo: {e}")
                import traceback; traceback.print_exc()

    if not all_results:
        print("\nNo se procesaron grupos. Revisa los archivos CSV.")
        sys.exit(1)

    if backend == 'rest':
        insert_to_supabase_rest(all_results, dry_run=dry_run)
        print("\n✓ Completado (REST).")
        return

    print(f"\nConectando a Supabase...")
    try:
        conn = psycopg2.connect(db_url)
    except Exception as e:
        print(f"ERROR de conexión: {e}")
        sys.exit(1)

    print(f"Insertando {len(all_results)} grupos en Supabase...")
    insert_to_supabase(conn, all_results)
    conn.close()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from gs_automation.db import PostgresDbClient
    # Camino Postgres: única llamada de esta carga (excluyente con el camino REST).
    _refresh_analytics_after_write(PostgresDbClient(db_url), all_results, dry_run)

    print("\n✓ Completado. Recarga el dashboard para ver los datos reales.")


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    paths = []
    dry_run = False
    i = 1
    while i < len(sys.argv):
        arg = sys.argv[i]
        if arg == '--dry-run':
            dry_run = True
        elif arg == '--folder':
            i += 1
            paths.extend(sorted(glob.glob(os.path.join(sys.argv[i], '*.csv'))))
        else:
            paths.append(arg)
        i += 1

    if not paths:
        print("No se encontraron archivos CSV.")
        sys.exit(1)

    main(paths, dry_run=dry_run)
