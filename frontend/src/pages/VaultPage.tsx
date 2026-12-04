import { useMemo, useState } from "react";
import { useLibrary, useProgressVersion } from "../lib/library";
import { sortLibrary } from "../lib/filters";
import { SeriesCard } from "../components/SeriesCard";
import { AddComicModal } from "../components/ingest/AddComicModal";
import "../styles/library.css";

/** #/vault — series marked private, reached only from More → Private. They stay off Home,
 *  Library, Search and Calendar; no password for now. "Add" imports a comic straight in here
 *  (a pasted link, or a title search of the private sources). */
export default function VaultPage() {
  const { vault } = useLibrary();
  const progressVersion = useProgressVersion();
  const [adding, setAdding] = useState(false);
  const shown = useMemo(() => {
    void progressVersion;
    return sortLibrary(vault, "recent");
  }, [vault, progressVersion]);

  return (
    <main className="lib">
      <header className="lib-head">
        <h1>Private</h1>
        <span className="lib-count">
          {shown.length} series
        </span>
        <button className="lib-add" onClick={() => setAdding(true)}>
          + Add
        </button>
      </header>
      {!shown.length ? (
        <div className="lib-empty">
          <p>Nothing here yet. Use “+ Add” to paste a link, or open a series and use “Move to Private”.</p>
        </div>
      ) : (
        <div className="lib-grid">
          {shown.map((s) => (
            <SeriesCard key={s.slug} s={s} />
          ))}
        </div>
      )}
      {adding && <AddComicModal group="private" onClose={() => setAdding(false)} />}
    </main>
  );
}
