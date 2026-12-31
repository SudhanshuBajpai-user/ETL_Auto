import { useEffect, useRef, useState } from "react";
import Plotly from "plotly.js-dist-min";

function isValidFigure(figure) {
  return (
    figure &&
    typeof figure === "object" &&
    Array.isArray(figure.data) &&
    figure.data.length > 0
  );
}

export default function PlotlyChart({ figure, title }) {
  const containerRef = useRef(null);
  const [renderError, setRenderError] = useState(null);

  useEffect(() => {
    const node = containerRef.current;
    if (!node || !isValidFigure(figure)) {
      return undefined;
    }

    setRenderError(null);

    const layout = {
      ...(figure.layout && typeof figure.layout === "object"
        ? figure.layout
        : {}),
      autosize: true,
      paper_bgcolor: "rgba(0,0,0,0)",
      plot_bgcolor: "#ffffff",
      margin: {
        l: 48,
        r: 20,
        t: 44,
        b: 48,
        ...(figure.layout?.margin || {}),
      },
      font: {
        family:
          '-apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif',
        size: 12,
        color: "#18202c",
        ...(figure.layout?.font || {}),
      },
    };

    const config = {
      responsive: true,
      displaylogo: false,
      modeBarButtonsToRemove: ["lasso2d", "select2d"],
    };

    let observer;

    try {
      Plotly.react(node, figure.data, layout, config);

      if (typeof ResizeObserver !== "undefined") {
        observer = new ResizeObserver(() => {
          if (node) {
            Plotly.Plots.resize(node);
          }
        });
        observer.observe(node);
      }
    } catch (err) {
      setRenderError("Unable to render this visualization.");
    }

    return () => {
      if (observer) {
        observer.disconnect();
      }
      if (node) {
        try {
          Plotly.purge(node);
        } catch {
          // Ignore cleanup errors on unmounted nodes.
        }
      }
    };
  }, [figure]);

  if (!isValidFigure(figure)) {
    return (
      <div className="chart-fallback">
        No chart data available for {title || "this visualization"}.
      </div>
    );
  }

  if (renderError) {
    return <div className="chart-fallback">{renderError}</div>;
  }

  return <div ref={containerRef} className="plotly-container" />;
}
