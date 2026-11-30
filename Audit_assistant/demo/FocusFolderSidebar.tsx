import { useNavigate } from "react-router-dom";
import { MessageSquare } from "lucide-react";
import { AccountSidebar as ProductionSidebar, type SidebarProps } from "../src/features/focus-users/AccountSidebar";

export function AccountSidebar(props: SidebarProps) {
  const navigate = useNavigate();
  return <ProductionSidebar {...props} footer={
    <button className="add-account-button" type="button" onClick={() => navigate("/tasks/demo-job-scenic/outputs/61001#comments")}>
      <MessageSquare size={16} />返回示例评论
    </button>
  } />;
}
