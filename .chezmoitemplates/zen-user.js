// Managed by chezmoi; replayed over prefs.js at every startup.
// Portable overrides only: no profile state, IDs, accounts, URLs or timestamps.

// Startup.
user_pref("browser.startup.homepage", "about:newtab");
user_pref("browser.startup.page", 1);

// userChrome.css support.
user_pref("toolkit.legacyUserProfileCustomizations.stylesheets", true);

// Zen UI.
user_pref("zen.downloads.download-animation", false);
user_pref("zen.library.enabled", true);
user_pref("zen.mediacontrols.enabled", false);
user_pref("zen.urlbar.open-on-startup", false);
user_pref("zen.urlbar.replace-newtab", true);
user_pref("zen.view.compact.hide-tabbar", false);
user_pref("zen.view.sidebar-expanded", true);

// Zen chrome.
user_pref("zen.tabs.show-newtab-vertical", false);
user_pref("zen.theme.border-radius", 0);
user_pref("zen.theme.content-element-separation", 0);
user_pref("zen.view.compact.animate-sidebar", false);
user_pref("zen.view.compact.enable-at-startup", true);
user_pref("zen.view.compact.hide-toolbar", true);
user_pref("zen.view.compact.show-background-tab-toast", false);
user_pref("zen.view.compact.show-sidebar-and-toolbar-on-hover", false);
user_pref("zen.view.compact.toolbar-hide-after-hover.duration", 0);
user_pref("zen.view.enable-loading-indicator", false);
user_pref("zen.view.grey-out-inactive-windows", false);
user_pref("zen.view.show-newtab-button-top", false);
user_pref("zen.watermark.enabled", true);
user_pref("zen.window-sync.enabled", false);
user_pref("zen.workspaces.separate-essentials", false);
user_pref("zen.workspaces.switch-animation-duration", 0);

// URL bar: no suggestions.
user_pref("browser.urlbar.allowSearchSuggestionsForSimpleOrigins", false);
user_pref("browser.urlbar.recentsearches.featureGate", false);
user_pref("browser.urlbar.shortcuts.history", false);
user_pref("browser.urlbar.shortcuts.tabs", false);
user_pref("browser.urlbar.shortcuts.workspaces", false);
user_pref("browser.urlbar.showSearchSuggestionsFirst", false);
user_pref("browser.urlbar.suggest.addons", false);
user_pref("browser.urlbar.suggest.amp", false);
user_pref("browser.urlbar.suggest.calculator", false);
user_pref("browser.urlbar.suggest.clipboard", false);
user_pref("browser.urlbar.suggest.engines", false);
user_pref("browser.urlbar.suggest.history", false);
user_pref("browser.urlbar.suggest.importantDates", false);
user_pref("browser.urlbar.suggest.mdn", false);
user_pref("browser.urlbar.suggest.openpage", false);
user_pref("browser.urlbar.suggest.quickactions", false);
user_pref("browser.urlbar.suggest.realtimeOptIn", false);
user_pref("browser.urlbar.suggest.recentsearches", false);
user_pref("browser.urlbar.suggest.remotetab", false);
user_pref("browser.urlbar.suggest.searches", false);
user_pref("browser.urlbar.suggest.sports", false);
user_pref("browser.urlbar.suggest.topsites", false);
user_pref("browser.urlbar.suggest.trending", false);
user_pref("browser.urlbar.suggest.weather", false);
user_pref("browser.urlbar.suggest.wikipedia", false);
user_pref("browser.urlbar.suggest.yelp", false);
user_pref("browser.urlbar.suggest.yelpRealtime", false);

// New tab: empty.
user_pref("browser.newtabpage.activity-stream.feeds.system.topsites", false);
user_pref("browser.newtabpage.activity-stream.improvesearch.topSiteSearchShortcuts", false);
user_pref("browser.newtabpage.activity-stream.section.highlights.includeBookmarks", false);
user_pref("browser.newtabpage.activity-stream.section.highlights.includeDownloads", false);
user_pref("browser.newtabpage.activity-stream.section.highlights.includeVisited", false);
user_pref("browser.newtabpage.activity-stream.showSearch", false);
user_pref("browser.topsites.useRemoteSetting", false);

// Privacy: no history; keep cache and cookies.
user_pref("browser.contentblocking.category", "standard");
user_pref("places.history.enabled", false);
user_pref("privacy.clearOnShutdown_v2.cache", false);
user_pref("privacy.clearOnShutdown_v2.cookiesAndStorage", false);
user_pref("privacy.history.custom", true);
user_pref("privacy.sanitize.sanitizeOnShutdown", true);
user_pref("privacy.sanitize.timeSpan", 0);
user_pref("privacy.userContext.enabled", false);

// No speculative networking.
user_pref("network.dns.disablePrefetch", true);
user_pref("network.http.speculative-parallel-limit", 0);
user_pref("network.prefetch-next", false);

// Firefox's sidebar on the right.
user_pref("sidebar.position_start", false);

// Interface.
user_pref("accessibility.typeaheadfind.flashBar", 0);
user_pref("browser.aboutConfig.showWarning", false);
user_pref("browser.display.document_color_use", 0);
user_pref("browser.toolbars.bookmarks.visibility", "never");
user_pref("browser.warnOnQuitShortcut", false);
user_pref("dom.forms.autocomplete.formautofill", true);
user_pref("layout.spellcheckDefault", 0);
user_pref("media.videocontrols.picture-in-picture.video-toggle.enabled", false);
user_pref("ui.prefersReducedMotion", 1);

// Pairs with the seeded handlers.json.
user_pref("browser.download.viewableInternally.typeWasRegistered.avif", true);
user_pref("browser.download.viewableInternally.typeWasRegistered.jxl", true);
user_pref("browser.download.viewableInternally.typeWasRegistered.webp", true);

// Locale and fonts: the only language-revealing block.
user_pref("browser.translations.automaticallyPopup", false);
user_pref("browser.translations.neverTranslateLanguages", "ko");
user_pref("font.default.ko", "serif");
user_pref("font.language.group", "ko");
user_pref("font.name.monospace.ko", "JuliaMono");
user_pref("font.name.monospace.x-western", "JuliaMono");
user_pref("font.name.sans-serif.ko", "NanumGothic");
user_pref("font.name.sans-serif.x-western", "Noto Serif");
user_pref("font.name.serif.ko", "NanumGothic");
user_pref("font.name.serif.x-western", "Noto Serif");
