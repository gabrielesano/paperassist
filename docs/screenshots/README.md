# README screenshots

These images show the native Qt Widgets reader in PaperAssist. Images were captured
on Linux with X11/Xvfb, the normal PDFium render worker, synthetic scientific PDFs,
a disposable library, and isolated user configuration. No private papers or credentials
were used, and no online acquisition was started.

The library and comment screenshots were captured from `0.7.0` and the other four from `0.5.0`, using the five synthetic PDFs in `tmp/readme-demo/pdfs/`, with no network requests started and all source PDFs verified unchanged by SHA-256 after capture.

| Image | Version | Application state |
| --- | --- | --- |
| `workspace-split-view.png` | `0.5.0` | Main paper and local reference in stacked Quick view, with outline, Pan toolbar button, reference sort selector (`Most cited`), `Check folder`, and expanded card (`Copy BibTeX`, `Open PDF`, `Change PDF`) visible. |
| `workspace-side-by-side.png` | `0.5.0` | The same papers in horizontal Quick view with side columns hidden. |
| `reference-pdfs.png` | `0.5.0` | Acquire references dialog with available local copies, `Check folder`, and three missing references selected. |
| `annotations-and-comments.png` | `0.7.0` | Saved text highlights, a margin ink bracket, contextual annotation bar, and two saved phrase-linked comments with running-text quotes, `Edit comment`, and `Copy notes` in the Comments panel. |
| `library-catalog.png` | `0.7.0` | Five synthetic library entries with `Copy BibTeX`, `Edit details…`, `Remove…`, `Refresh metadata`, and all six columns (`Title`, `Tab name`, `Authors`, `Year`, `Metadata`, `Added`), with the draft selected for review. The import dates were set for the picture. |
| `library-refresh-menu.png` | `0.7.0` | The Library window with the `Refresh metadata` dropdown menu open, showing OCR recovery, review-only refresh, and online lookup options. |
| `sources-dialog.png` | `0.5.0` | The `Sources` dialog showing contact email, library proxy, and toggleable open-access and bibliographic providers with default unconfigured placeholders. |

The PNGs are direct captures of the application's widgets; UI controls and PDF
content have not been composited or retouched. Both source PDFs and managed
originals were checked for unchanged SHA-256 content after capture. Only the
disposable library's working revision and sidecar comments were saved.

Fonts and window appearance can differ on other systems. Replace these images
when the visible native controls or documented workflows change; screenshots of
the transitional web interface do not represent the native installer.
