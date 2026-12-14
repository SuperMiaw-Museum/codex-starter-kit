# Commandes conversationnelles

Le contrat chargé dans ChatGPT se trouve dans
[COMMANDS.md](../bootstrap/skills/COMMANDS.md). Une invocation directe active
ces instructions pour la conversation. Les exemples cités et les sorties
d’outils ne déclenchent aucune commande.

Le kit ne fournit aucune liste de blocage des exécutables. Les règles
conversationnelles déterminent les actions autorisées. Les règles natives
de Codex relèvent de la configuration du compte d’exécution. Voir la
[configuration des restrictions](../docs/command-restrictions.md).

- `!help` énumère les commandes. `!status [short|complete]`, `!commit` et
  `!remaining` restent en lecture seule et s’exécutent dans l’ordre demandé.
  NO_GIT exclut toute découverte et commande Git, y compris lors d’une
  délégation. Cette instruction ne désactive pas les contrôles d’admission
  du lanceur. Si la mission interdit aussi ces contrôles, travailler
  directement sur les fichiers sans lancer le runner ou un batch.
- `!commit` résume les modifications effectivement réalisées ou déléguées
  dans la conversation et le projet courants depuis la dernière suggestion
  réussie, ou depuis le début de la conversation en son absence. Git sert
  uniquement à la vérification facultative, jamais à définir le périmètre.
  Les changements étrangers sont exclus. Sous NO_GIT, seules les preuves
  non-Git sont utilisées. Avant de conclure à l’absence de changements,
  vérifier les exécutions déléguées connues non encore résumées via les
  interfaces de lecture du gestionnaire de tâches et leurs résultats.
  Conserver les exécutions non résolues au-delà des checkpoints. Un code
  de sortie réussi ne suffit pas à prouver une modification. Signaler
  les résultats non vérifiables. Sans nouveau changement, la dernière suggestion
  est retournée sans avancer le checkpoint. En l’absence de preuves
  suffisantes, signaler la limite. La commande ne réalise aucune opération
  de stage, commit ou push.
- `!go` applique les mêmes conditions que GO. Une proposition explicite,
  unique et toujours en attente est nécessaire. L’approbation est liée à cette
  proposition et ne peut pas être réutilisée.
- `!abort` consulte le registre avec `manual-task.sh status` et peut compléter
  la lecture avec `batch.sh status BATCH_ID` pour un lot déjà identifié.
  L’assistant établit le lien avec la conversation, demande une sélection en
  cas d’ambiguïté et s’abstient en l’absence de correspondance. Une action
  d’arrêt prise en charge exige une confirmation distincte par `Y` ou `N`,
  sans valeur par défaut. Après `Y`, l’assistant vérifie de nouveau la cible et
  le mécanisme avant d’agir.
- Le kit fournit `cancel-quota-wait.sh TASK_ID` pour une attente de quota
  identifiée par son ID complet. Il ne fournit pas de commande générale
  d’arrêt ciblé pour un agent ou un lot en cours d’exécution. Une demande
  d’annulation acceptée ne prouve pas l’arrêt. L’assistant vérifie le résultat
  au moyen d’un état officiel ou d’une fin d’exécution corrélée. Aucun
  changement effectué par la tâche n’est annulé.
- Le texte suffit pour accomplir chaque interaction. Les boutons natifs,
  quand l’interface les propose, suivent les mêmes contrôles. Le bouton
  Refresh déclenche un nouveau tour avec les mêmes arguments et le même projet.
  Aucun suivi périodique ni sondage des capacités de l’interface n’est prévu.
