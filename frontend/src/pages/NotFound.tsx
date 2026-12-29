import { ButtonLink } from "../components/ui/Button";
import { PageHeader } from "../components/ui/PageHeader";

export function NotFound() {
  return (
    <div>
      <PageHeader title="Page not found" description="There is no screen at this address." />
      <ButtonLink to="/">Back to Tasks</ButtonLink>
    </div>
  );
}
