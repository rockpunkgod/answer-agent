//! Keep three model workers available without running two copies of the same ticket.
use super::*;
use std::{
    collections::HashSet,
    sync::{Arc, Mutex, mpsc},
    thread,
};

type Input = (Job, Settings);
pub struct Pool {
    sender: Option<mpsc::Sender<Input>>,
    inflight: Arc<Mutex<HashSet<Job>>>,
    workers: Vec<thread::JoinHandle<()>>,
}
impl Pool {
    pub fn start(
        job: impl Fn(Job, &Settings) -> Result<(), String> + Send + Sync + 'static,
    ) -> std::io::Result<Self> {
        let (sender, receiver) = mpsc::channel::<Input>();
        let receiver = Arc::new(Mutex::new(receiver));
        let inflight = Arc::new(Mutex::new(HashSet::<Job>::new()));
        let job = Arc::new(job);
        let mut pool = Self {
            sender: Some(sender),
            inflight: inflight.clone(),
            workers: Vec::new(),
        };
        for i in 0..3 {
            let (rx, pending, run) = (receiver.clone(), inflight.clone(), job.clone());
            pool.workers
                .push(
                    thread::Builder::new()
                        .name(format!("model-{i}"))
                        .spawn(move || {
                            loop {
                                let incoming = rx.lock().unwrap_or_else(|e| e.into_inner()).recv();
                                let Ok((id, cfg)) = incoming else { break };
                                let outcome =
                                    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                                        run(id, &cfg)
                                    }));
                                let err = match outcome {
                                    Ok(Ok(())) => None,
                                    Ok(Err(e)) => Some(e),
                                    Err(_) => Some("模型线程异常退出本轮处理".into()),
                                };
                                if let Some(error) = err {
                                    crate::service::log::Log::new(&cfg.home).write(
                                        "ERROR",
                                        "autopilot",
                                        &format!("工单任务 {id:?}：{error}"),
                                    )
                                }
                                pending
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .remove(&id);
                            }
                        })?,
                );
        }
        Ok(pool)
    }
    pub fn tick(&self, cfg: &Settings, store: &mut Store) -> Result<(), String> {
        let time = now();
        let settle = cfg.values["settle_seconds"].as_f64().unwrap_or(20.);
        store
            .connection()
            .execute(
                "UPDATE questions SET status='READY' WHERE status='COLLECTING' AND updated_at<=?",
                [time - settle],
            )
            .map_err(|e| e.to_string())?;
        // The marker and the make-up ticket must survive interruption together.
        {
            let tx = store
                .connection_mut()
                .transaction_with_behavior(TransactionBehavior::Immediate)
                .map_err(|e| e.to_string())?;
            let marker = rows(
                &tx,
                "SELECT key FROM kv WHERE key GLOB 'photo_coverage:[0-9]*' ORDER BY rowid LIMIT 1",
                [],
            )
            .map_err(|e| e.to_string())?
            .pop();
            if let Some(v) = marker {
                let key = s(&v["key"]);
                if let Some(id) = key
                    .strip_prefix("photo_coverage:")
                    .and_then(|x| x.parse().ok())
                {
                    crate::service::question_review::queue_missing_photos(&tx, id)
                        .map_err(|e| e.message)?;
                }
                tx.execute("DELETE FROM kv WHERE key=?", [key])
                    .map_err(|e| e.to_string())?;
            }
            tx.commit().map_err(|e| e.to_string())?;
        }
        let jobs = super::ready_jobs(store, time).map_err(|e| e.to_string())?;
        let sender = self.sender.as_ref().ok_or("模型工作队列已关闭")?;
        for job in jobs {
            let mut ids = self.inflight.lock().unwrap_or_else(|e| e.into_inner());
            if !ids.insert(job) {
                continue;
            }
            if sender
                .send((
                    job,
                    Settings {
                        home: cfg.home.clone(),
                        values: cfg.values.clone(),
                    },
                ))
                .is_err()
            {
                ids.remove(&job);
                return Err("模型工作队列已关闭".into());
            }
        }
        Ok(())
    }
}
impl Drop for Pool {
    fn drop(&mut self) {
        self.sender.take();
        for handle in self.workers.drain(..) {
            let _ = handle.join();
        }
    }
}
