import { Suspense, lazy, useEffect, useState } from "react";
import { fetchAnalysisFigure, getApiErrorMessage } from "../api/datasets";

const PlotlyChart = lazy(() => import("./PlotlyChart"));

export default function RemotePlotlyChart({
  uploadId,
  figureId,
  inlineFigure,
  title,
}) {
  const [figure, setFigure] = useState(inlineFigure || null);
  const [loading, setLoading] = useState(!inlineFigure);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (inlineFigure) {
      setFigure(inlineFigure);
      setLoading(false);
      setError(null);
      return undefined;
    }

    let cancelled = false;
    setLoading(true);
    setError(null);
    setFigure(null);

    fetchAnalysisFigure(uploadId, figureId)
      .then((data) => {
        if (!cancelled) {
          setFigure(data || null);
          setLoading(false);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(
            getApiErrorMessage(err, `Unable to load chart "${title}".`)
          );
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [uploadId, figureId, inlineFigure, title]);

  if (loading) {
    return <div className="chart-fallback">Loading chart data...</div>;
  }

  if (error) {
    return (
      <div className="chart-fallback" role="alert">
        {error}
      </div>
    );
  }

  return (
    <Suspense
      fallback={<div className="chart-fallback">Loading visualization...</div>}
    >
      <PlotlyChart figure={figure} title={title} />
    </Suspense>
  );
}
