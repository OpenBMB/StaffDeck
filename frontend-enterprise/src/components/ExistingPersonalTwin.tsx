import { ArrowUpRight } from 'lucide-react';

import { Button } from '@/components/ui';
import EmployeeAvatar from '@/components/EmployeeAvatar';
import { employeeDisplayName } from '@/employee';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';
import './personal-twin.css';

export default function ExistingPersonalTwin({
  agent, onOpen, onCancel,
}: {
  agent: AgentProfileRead;
  onOpen: () => void;
  onCancel: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="grid min-w-0 gap-4">
      <div className="personal-twin-intro">
        <EmployeeAvatar
          agent={agent} size={54} radius={14}
          className="personal-twin-existing-avatar"
        />
        <div className="min-w-0">
          <h3 className="break-words">{employeeDisplayName(agent)}</h3>
          <p>{t('每个账号只能创建一个个人分身。')}</p>
        </div>
      </div>
      <div className="personal-twin-actions">
        <Button variant="outline" onClick={onCancel}>{t('关闭')}</Button>
        <Button className="personal-twin-primary" onClick={onOpen}>
          {t(agent.status === 'active' ? '打开我的分身' : '管理已有分身')}
          <ArrowUpRight size={16} aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}
