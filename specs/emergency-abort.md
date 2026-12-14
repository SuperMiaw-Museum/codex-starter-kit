# Annulation d’urgence
Implémenter une interface native du Task Manager pour annuler une tâche ou un batch identifié, avec !abort comme autorisation directe sans seconde confirmation; sélection uniquement si ambiguïté. Limiter la cible aux exécutions de la conversation et du projet; ne jamais tuer des processus arbitraires. Enregistrer durablement l'annulation avant signaux et synchroniser avec admission scheduler et auto-recovery; empêcher toute reprise ou tâche suivante du batch, y compris courses concurrentes. SIGINT immédiat, délai configurable 10 s, SIGTERM puis délai configurable 5 s, SIGKILL des résidus identifiés. Ne pas attendre si déjà terminé. Vérifier identité des processus et descendants, réutilisation PID, isolation groupe, superviseur hors cible, arrêt effectif avant libération des verrous; conserver fence si incertain. Finaliser état et notification END sans double publication, préserver modifications partielles. Annuler aussi quota wait. Documenter limites des 15 s (délai avant SIGKILL, pas garantie de disparition). Mettre à jour COMMANDS et contrats techniques; tests isolés avec processus factices, courses, batch, quota recovery, idempotence, aucun signal aux tâches réelles.

## Interface du Task Manager

L’interface du kit est `bootstrap/orchestration/task-manager.sh`. Le client
utilise la même valeur aléatoire `CODEX_STARTER_KIT_CONVERSATION` au lancement
et au contrôle. Cette valeur est une chaîne de 32 caractères hexadécimaux
minuscules, distincte pour chaque conversation. C’est une liaison de portée
entre outils coopératifs exécutés sous le même UID. Les commandes acceptent
un projet canonique et un ID complet de tâche ou de batch.

```text
task-manager.sh PROJECT list
task-manager.sh PROJECT status task TASK_ID
task-manager.sh PROJECT abort task TASK_ID
task-manager.sh PROJECT status batch BATCH_ID
task-manager.sh PROJECT abort batch BATCH_ID
```

`list` renvoie les tâches directes de la portée. Le client conserve les
identifiants de batch annoncés au lancement. Les workers d’un batch utilisent
l’ID du batch pour l’annulation. L’annulation d’un batch exige
que toutes ses tâches aient le projet indiqué comme projet principal. Les
exécutions anciennes sans clé de conversation et les tâches manuelles sont
hors de cette interface. Le dépôt fournit la commande et le protocole de
conversation. Le client hôte fournit les éventuels contrôles de sélection.

La requête est idempotente et retourne un état JSON. Un code de retour CLI
nul indique que l’opération a abouti. Vérifier l’état de la cible dans le
JSON pour distinguer demande en cours, exécution terminée et arrêt incertain.
Les enregistrements terminaux des tâches restent consultables pendant
24 heures, puis peuvent être purgés. Les marqueurs des batches restent
dans leur répertoire d’état. La finalisation des tâches reste à la charge de
leur superviseur. Elle engage l’état terminal avant d’émettre l’unique END
via le canal existant. Une panne entre cet engagement et la notification
peut empêcher la livraison.

## Admission et arrêt

Le verrou du registre sérialise la demande durable et l’admission des workers,
des exécutions Codex et des reprises automatiques. Si une admission a déjà
gagné la course, le superviseur annule l’exécution admise. Une demande de
batch ferme l’admission suivante et rend le batch non reprenable. Une attente
de quota annulée ne lance pas Codex, même si la reprise a déjà été réclamée
mais que son processus n’a pas encore franchi l’admission.

Le superviseur cible son arbre d’exécution, dont les descendants réadoptés par
le sous-récupérateur Linux. Il utilise procfs pour vérifier la filiation et
l’identité, puis des pidfds pour éviter les signaux adressés à un PID recyclé.
Il reste hors cible, comme le processus de capture des sorties. Les sessions
de lancement sont isolées. Les observations sont répétées pour couvrir les
forks concurrents, et la vérification finale du sous-récupérateur conditionne
la suppression du fence. Toute quiescence incertaine laisse le fence en place
et produit l’état `unknown` lorsque le superviseur peut publier le résultat.

Après observation de la demande, le superviseur envoie SIGINT, puis SIGTERM
après `CODEX_STARTER_KIT_ABORT_INT_SECONDS` (10 secondes par défaut), puis
SIGKILL après `CODEX_STARTER_KIT_ABORT_TERM_SECONDS` (5 secondes par défaut).
Les deux délais sont des nombres finis et positifs ou nuls. Dès que la fin
est constatée, l’escalade s’arrête. Les 15 secondes par défaut représentent
le délai avant SIGKILL pour les résidus observés. La détection, la capture, la
vérification finale et la publication prennent un temps supplémentaire. Un
processus bloqué dans le noyau peut subsister après SIGKILL. Le mécanisme
requiert Linux avec procfs et le support pidfd par le noyau et Python.
