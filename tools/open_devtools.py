"""
Ouvre un site dans Chromium avec les DevTools, en neutralisant
les blocages côté client les plus courants.

Installation :
    pip install playwright
    playwright install chromium

Usage :
    python ouvrir_devtools.py https://exemple.com
"""
import re
import sys

from playwright.sync_api import sync_playwright

# Injecté dans chaque page et iframe AVANT les scripts du site
PROTECTIONS = """
(() => {
  // Retire les 'debugger' fabriqués à la volée : Function('debu' + 'gger')
  const FunctionOrigine = Function;
  const nettoyer = (args) => args.map(
    (x) => typeof x === 'string' ? x.replace(/\\bdebugger\\b/g, 'void 0') : x);
  const FunctionFiltree = new Proxy(FunctionOrigine, {
    apply: (cible, ctx, args) => Reflect.apply(cible, ctx, nettoyer(args)),
    construct: (cible, args, nt) => Reflect.construct(cible, nettoyer(args), nt),
  });
  FunctionOrigine.prototype.constructor = FunctionFiltree;
  window.Function = FunctionFiltree;

  // Bloque window.open, en renvoyant une fausse fenêtre pour tromper le site
  window.open = () => ({
    closed: false, focus() {}, blur() {}, close() {}, postMessage() {},
    location: {}, document: { write() {}, close() {} },
  });

  // Même filtre pour eval('debugger'), même si la chaîne est construite au vol
  const evalOrigine = window.eval;
  window.eval = (code) => evalOrigine(nettoyer([code])[0]);

  // Empêche le site d'intercepter les raccourcis des DevTools
  window.addEventListener('keydown', (e) => {
    const k = (e.key || '').toLowerCase();
    const raccourci =
      k === 'f12' || k === 'f8' ||
      ((e.ctrlKey || e.metaKey) && (e.shiftKey || e.altKey) && ['i','j','c'].includes(k)) ||
      ((e.ctrlKey || e.metaKey) && k === 'u');
    if (raccourci) e.stopImmediatePropagation();
  }, true);

  // Rétablit le clic droit
  window.addEventListener('contextmenu', (e) => e.stopImmediatePropagation(), true);

  // Trompe la détection par différence de taille de fenêtre
  Object.defineProperty(window, 'outerWidth',  { get: () => window.innerWidth });
  Object.defineProperty(window, 'outerHeight', { get: () => window.innerHeight });

  // Empêche le site de vider la console ou de fermer l'onglet
  // disable-devtool détecte les DevTools via la console : on la rend muette.
  // Fait avant le chargement du site, la bibliothèque mémorise ces versions vides.
  const vide = () => {};
  for (const m of ['log','table','clear','dir','dirxml','debug','info','trace']) {
    Object.defineProperty(console, m, { get: () => vide, set: () => {} });
  }
  window.close = () => {};
})();
"""

# Bibliothèques anti-DevTools connues (à compléter selon le site)
SCRIPTS_BLOQUES = re.compile(r"disable-devtool|devtools?-detect", re.I)


# Le mot-clé debugger, sauf propriété (x.debugger) ou clé d'objet (debugger:)
DEBUGGER = re.compile(r"(?<![.\w$])debugger(?![\w$])(?!\s*:)")


def retirer_debugger(route):
    """Réécrit les pages et scripts pour supprimer les 'debugger'."""
    if route.request.resource_type not in ("document", "script"):
        return route.continue_()
    try:
        reponse = route.fetch()
        corps = reponse.text()
    except Exception:
        return route.continue_()
    nouveau, nombre = DEBUGGER.subn("void 0", corps)
    if nombre:
        print(f"{nombre} 'debugger' retiré(s) : {route.request.url[:100]}")
        route.fulfill(response=reponse, body=nouveau)
    else:
        route.fulfill(response=reponse)


# Domaines publicitaires à bloquer (à compléter avec l'onglet Network)
PUBS = re.compile(
    r"^https?://([^/]+\.)?(intelligenceadx\.com|adsco\.re|rowdymudwort\.com|"
    r"llvpn\.com|histats\.com)[:/]", re.I)


def main():
    if len(sys.argv) < 2:
        sys.exit("Usage : python ouvrir_devtools.py <url>")
    url = sys.argv[1]

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir="./profil_devtools",
            headless=False,
            no_viewport=True,
            service_workers="block",
            args=["--auto-open-devtools-for-tabs"],
            ignore_default_args=["--enable-automation"],
        )
        context.add_init_script(PROTECTIONS)
        context.route("**/*", retirer_debugger)
        context.route(SCRIPTS_BLOQUES, lambda route: route.abort())
        context.route(PUBS, lambda route: route.abort())

        page = context.pages[0] if context.pages else context.new_page()
        # Nouvel onglet : garantit que les DevTools s'ouvrent après la config
        nouvelle = context.new_page()
        page.close()
        # Ferme tout onglet ouvert ensuite (liens _blank, pop-ups au clic)
        context.on("page", lambda popup: popup.close())
        nouvelle.goto(url, wait_until="domcontentloaded")

        print("Dans les DevTools, fais Ctrl+F8 (Cmd+F8 sur Mac) pour ignorer les 'debugger'.")
        print("Ferme la fenêtre du navigateur pour quitter.")
        context.wait_for_event("close", timeout=0)


if __name__ == "__main__":
    main()