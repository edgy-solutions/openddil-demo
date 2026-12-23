// The note a region panel shows when the gateway left rows out of its figures.
import { rowsLeftOutText } from '../lib/regionFormat';

export default function RowsLeftOutNote({ n, testId }: { n: number; testId: string }) {
  if (n <= 0) return null;
  return (
    <div className="text-[10px] text-amber-400 mt-1" data-testid={testId}>
      {rowsLeftOutText(n)}
    </div>
  );
}
