import ReactMarkdown from "react-markdown";
import { api } from "../api";
import { useAsync } from "../useAsync";

/** The finished article, rendered. Image srcs in the markdown are relative
 * (`../images/x.png`) — rewrite them to the backend's image endpoint. */
export function ArticleView({ jobId }: { jobId: string }) {
  const article = useAsync(() => api.getArticle(jobId), [jobId]);

  if (article.error) return null; // not exported yet — nothing to show
  if (!article.data) return null;

  const toImageUrl = (src: string) =>
    src.includes("images/")
      ? `/api/jobs/${jobId}/images/${src.split("/").pop()}`
      : src;

  return (
    <section>
      <h3>Article</h3>
      <article className="article">
        <ReactMarkdown urlTransform={(url) => toImageUrl(url)}>
          {article.data.markdown}
        </ReactMarkdown>
      </article>
    </section>
  );
}
